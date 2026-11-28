"""Мастер первого запуска GovoRun: Tk-окно и реальные страницы (6.2b-2).

Чистые функции в верхней части тестируются без Tk-root. Окно не знает про
app/tray, не грузит STT-движок и не запускает распознавание: проверка
микрофона пишет 2,5 с в память, проверка модели только читает файлы.

Фоновые потоки существуют только для mic/model check; результат возвращается
в Tk исключительно через ``window.after``. Все остальные методы вызываются
в потоке, создавшем окно.
"""
from __future__ import annotations

import inspect
import math
import os
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import Any, Callable

from PIL import Image, ImageTk

from audio.capture import AudioCapture
from core.paths import resource_path
from inject import clipboard_history as clipboard_api
from winplat import shortcuts
from ui import settings_model, wizard
from ui.controls import Field, Segmented, Select
from ui.settings import (
    _display_capture_key,
    audio_devices,
    canonical_hotkey,
    run_mic_test,
    toggle_to_spec,
    validate_candidate,
)
from ui.strings import t
from ui.theme import SPACING, apply_theme, set_dpi_awareness
from ui.wizard import STEPS, WizardState

WINDOW_GEOMETRY = "760x720"
MIN_GEOMETRY = (760, 660)
BASE_WINDOW_SIZE = (760, 720)
BASE_MIN_SIZE = (760, 660)
SCREEN_MARGIN = 40
SCREEN_BOTTOM_MARGIN = 80
PROJECT_ROOT = Path(__file__).resolve().parent.parent
RAIL_WIDTH = 200
CONTENT_PADDING = SPACING["lg"]
MIN_WRAP_WIDTH = 360
THEME_MODES = ("system", "light", "dark")
PTT_CHOICES = ("f9", "mouse_x1", "mouse_x2", "mouse_middle")
TOGGLE_DISABLED = t("toggle.disabled")
TOGGLE_CHOICES = (TOGGLE_DISABLED, "ctrl+alt+space", "mouse_x2")
CAPTURE_FIELDS = ("cancel", "copy_last", "quit")
MIC_SECONDS = 2.5
MIC_SOUND_DBFS = -45.0
MIC_SOUND_GRACE_SECONDS = 2.0

STEP_ACTIVE = "active"
STEP_DONE = "done"
STEP_UPCOMING = "upcoming"


# --------------------------------------------------------------- pure helpers


def scaled_geometry(
    scale: float,
    *,
    screen_width: int | None = None,
    screen_height: int | None = None,
) -> tuple[str, tuple[int, int]]:
    """Геометрия и min-size мастера с учётом DPI и границ экрана."""
    factor = max(1.0, float(scale))
    width = int(round(BASE_WINDOW_SIZE[0] * factor))
    height = int(round(BASE_WINDOW_SIZE[1] * factor))
    if screen_width:
        width = min(width, max(BASE_MIN_SIZE[0], int(screen_width) - SCREEN_MARGIN))
    if screen_height:
        height = min(
            height,
            max(BASE_MIN_SIZE[1], int(screen_height) - SCREEN_BOTTOM_MARGIN),
        )
    min_width = min(int(round(BASE_MIN_SIZE[0] * factor)), width)
    min_height = min(int(round(BASE_MIN_SIZE[1] * factor)), height)
    return f"{width}x{height}", (min_width, min_height)


def needs_pages_scrollbar(
    content_height: int, canvas_height: int, *, slack: int = 2
) -> bool:
    """Скролл нужен при реальном переполнении; welcome — не исключение."""
    return int(content_height) > int(canvas_height) + int(slack)


def step_state(state: WizardState, index: int) -> str:
    """Класс шага в рельсе: active / done / upcoming (без Tk)."""
    if not 0 <= index < len(STEPS):
        raise IndexError(f"wizard step index out of range: {index}")
    if index == state.index:
        return STEP_ACTIVE
    if index < state.index or STEPS[index].key in state.completed_steps:
        return STEP_DONE
    return STEP_UPCOMING


def step_gate(state: WizardState) -> str:
    """Состояние гейта текущего шага: ready / hotkey_error / finish.

    Микрофон намеренно не гейтит «Далее»: непроверенный микрофон — не ошибка.
    """
    if state.is_last:
        return "finish"
    if state.step.key == "hotkeys" and wizard.hotkey_error(state.draft):
        return "hotkey_error"
    return "ready"


def gate_error(state: WizardState) -> str | None:
    """Сообщение, блокирующее Next; None — шаг пройден."""
    return state.validation_error()


def navigation_flags(state: WizardState) -> dict[str, bool]:
    """Доступность кнопок навигации; на последнем шаге «Далее» = «Готово»."""
    return {
        "back": state.index > 0,
        "skip": (not state.is_last) and state.skip_allowed(state.step),
        "next": state.can_finish() if state.is_last else state.can_next(),
    }


def back_visible(state: WizardState) -> bool:
    """На первом шаге кнопки «Назад» нет вовсе, а не просто disabled."""
    return navigation_flags(state)["back"]


def button_labels(state: WizardState) -> dict[str, str | None]:
    """Подписи кнопок; skip=None означает, что кнопку надо скрыть."""
    return {
        "back": t("wizard_ui.button.back"),
        "skip": t("wizard_ui.button.skip") if navigation_flags(state)["skip"] else None,
        "next": t("wizard_ui.button.finish")
        if state.is_last
        else t("wizard_ui.button.next"),
    }


def progress_text(state: WizardState) -> str:
    """Текст прогресса «Шаг N из 7»."""
    return t("wizard_ui.progress", current=state.index + 1, total=len(STEPS))


def clipboard_risk(history: Any, cloud: Any) -> bool:
    """True для True/None: включено или неизвестно — показываем предупреждение."""
    return any(value is not False for value in (history, cloud))


def clipboard_value_text(value: Any) -> str:
    """Три состояния для строки буфера обмена."""
    if value is True:
        return t("wizard_ui.clipboard.on")
    if value is False:
        return t("wizard_ui.clipboard.off")
    return t("wizard_ui.clipboard.unknown")


def mic_outcome(result: Any) -> tuple[bool, str]:
    """Вернуть (mic_ok, текст статуса) из результата run_mic_test."""
    if result is None:
        return False, t("wizard_ui.mic.idle")
    message = str(getattr(result, "message", result))
    if getattr(result, "error", False):
        return False, message
    silent = t("mic.silent")
    error_prefix = t("status.mic_error").split(":", 1)[0]
    ok = silent not in message and error_prefix not in message
    return ok, message


def mic_heard(peak: float) -> bool:
    """Один кадр выше порога — звук был (без Tk и без состояния окна)."""
    return math.isfinite(peak) and peak > MIC_SOUND_DBFS


def mic_live_state(
    peak: float,
    now: float,
    sound_seen: bool,
    last_sound_at: float,
    rms: float = -math.inf,
) -> tuple[bool, str | None]:
    """Решение live-индикатора: проверка «залипает» на всю сессию мастера.

    ``message=None`` означает «оставить предыдущий текст»: после первого
    слышимого кадра страница больше не должна показывать «ещё не проверен».
    Смена устройства сбрасывает флаги вызывающей стороной, поэтому с
    ``sound_seen=False`` результат снова ``False``.
    """
    if mic_heard(peak):
        rms_text = f"{rms:.1f}" if math.isfinite(rms) else "−∞"
        return True, t("status.mic_ok").format(peak=f"{peak:.1f}", rms=rms_text)
    if not sound_seen:
        return False, t("wizard_ui.mic.idle")
    if now - last_sound_at <= MIC_SOUND_GRACE_SECONDS:
        return True, None  # держим последний «Слышно · уровень …»
    return True, t("wizard_ui.mic.verified")


def summary_rows(
    state: WizardState,
    *,
    clipboard_warning: bool | None,
    autostart_requested: bool,
    desktop_requested: bool = False,
) -> tuple[tuple[str, str], ...]:
    """Строки сводки на последнем шаге; чистые данные для Tk и тестов."""
    primary = str(getattr(state.draft, "push_to_talk", "") or "")
    alt = str(getattr(state.draft, "push_to_talk_alt", "") or "")
    hotkey = " + ".join(part for part in (primary, alt) if part) or "—"
    mic = t("wizard_ui.done.mic_ok") if state.mic_ok else t("wizard_ui.done.mic_pending")
    auto = t("wizard_ui.done.on") if autostart_requested else t("wizard_ui.done.off")
    desktop = t("wizard_ui.done.on") if desktop_requested else t("wizard_ui.done.off")
    clip = (
        t("wizard_ui.done.risk")
        if clipboard_risk(clipboard_warning, False)
        else t("wizard_ui.done.clear")
    )
    return (
        (t("wizard_ui.done.hotkey"), hotkey),
        (t("wizard_ui.done.mic"), mic),
        (t("wizard_ui.done.autostart"), auto),
        (t("wizard_ui.done.desktop"), desktop),
        (t("wizard_ui.done.clipboard"), clip),
    )


def _resolve_settings(settings: dict[str, Any] | None) -> dict[str, Any]:
    """Явно переданный конфиг; без него — пустой settings и системная тема."""
    return settings if isinstance(settings, dict) else {}


def _theme_mode(settings: dict[str, Any]) -> str:
    """Тема из settings['ui']['theme']; неизвестное/отсутствие → system."""
    ui = settings.get("ui") if isinstance(settings, dict) else None
    mode = ui.get("theme") if isinstance(ui, dict) else None
    return mode if mode in THEME_MODES else "system"


def _notify(callback: Callable[..., Any] | None, payload: Any) -> bool:
    """Вызвать callback с payload, либо без аргументов; вернуть факт вызова."""
    if callback is None:
        return False
    try:
        parameters = list(inspect.signature(callback).parameters.values())
    except (TypeError, ValueError):
        parameters = []
    takes_payload = any(
        param.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        for param in parameters
    )
    if takes_payload:
        callback(payload)
    else:
        callback()
    return True


# ---------------------------------------------------------------------- window


class WizardWindow:
    """Окно мастера: root при parent=None, иначе Toplevel поверх чужого root.

    ``on_done`` получает результат ``wizard.finish`` (dict конфига);
    ``on_close`` вызывается по Escape/крестику. Callback может принимать
    один аргумент или вообще не принимать аргументов.
    """

    def __init__(
        self,
        parent: tk.Misc | None = None,
        settings: dict[str, Any] | None = None,
        on_done: Callable[..., Any] | None = None,
        on_close: Callable[..., Any] | None = None,
    ) -> None:
        self._owns_root = parent is None
        if parent is None:
            set_dpi_awareness()
            self.window: tk.Tk | tk.Toplevel = tk.Tk()
        else:
            self.window = tk.Toplevel(parent)
        self.parent = parent
        self.on_done = on_done
        self.on_close = on_close

        self.full_settings = _resolve_settings(settings)
        self.state = WizardState(settings=self.full_settings)
        self.theme = apply_theme(self.window, _theme_mode(self.full_settings))
        self.colors = self.theme.colors

        self._scale = max(
            1.0, float(self.window.winfo_fpixels("1i")) / 96.0
        )
        geometry, min_size = scaled_geometry(
            self._scale,
            screen_width=self.window.winfo_screenwidth(),
            screen_height=self.window.winfo_screenheight(),
        )
        self._window_geometry = geometry
        self._min_geometry = min_size
        self.window.title(t("wizard.title"))
        self.window.geometry(self._window_geometry)
        self.window.minsize(*self._min_geometry)
        self.window.configure(bg=self.colors["bg"])

        self._wrap_labels: list[tk.Label] = []
        self._skip_packed = False
        self._rail_buttons: list[tk.Button] = []
        self._rail_bars: list[tk.Frame] = []
        self._rail_items: list[tk.Frame] = []
        self._rail_icons: list[tk.Canvas] = []
        self.pages: dict[str, tk.Frame] = {}
        self._destroyed = False
        self._mic_testing = False
        self._mic_sound_seen = False
        self._mic_last_sound_at = 0.0
        self._live_audio: AudioCapture | None = None
        self._live_job: str | None = None
        self._model_check_started = False
        self._model_missing: bool | None = None
        self.mic_message = t("wizard_ui.mic.idle")
        self.mic_status_error = False
        self.autostart_requested = self._read_autostart()
        self.desktop_requested = self._read_desktop()
        self.clipboard_history = self._read_clipboard(clipboard_api.is_history_enabled)
        self.clipboard_cloud = self._read_clipboard(clipboard_api.is_cloud_upload_enabled)
        self.devices: list[tuple[str, str, str]] = []

        self._build()
        self._render()
        self.window.protocol("WM_DELETE_WINDOW", self.request_close)
        self.window.bind("<Escape>", lambda _event: self.request_close())

    @staticmethod
    def _read_clipboard(reader: Callable[[], Any]) -> Any:
        try:
            return reader()
        except Exception:  # noqa: BLE001 — реестр может быть недоступен
            return None

    @staticmethod
    def _read_autostart() -> bool:
        try:
            return bool(settings_model.autostart_enabled())
        except Exception:  # noqa: BLE001 — значение остаётся в окне, не в конфиге
            return False

    @staticmethod
    def _read_desktop() -> bool:
        try:
            return bool(shortcuts.is_desktop_enabled())
        except Exception:  # noqa: BLE001 — не мешаем мастеру
            return False

    # ------------------------------------------------------------- construction

    def _button(
        self,
        parent: tk.Misc,
        text: str,
        command: Callable[[], None],
        variant: str = "secondary",
    ) -> tk.Button:
        button = tk.Button(
            parent,
            text=text,
            bd=0,
            relief="flat",
            padx=SPACING["lg"],
            pady=SPACING["sm"],
            anchor="w",
            justify="left",
            cursor="hand2",
            font=(self.theme.ui_font, 11),
            highlightthickness=0,
            command=command,
        )
        button.bind(
            "<FocusIn>",
            lambda _event, b=button: b.configure(
                highlightthickness=2,
                highlightbackground=self.colors["accent"],
                highlightcolor=self.colors["accent"],
            ),
        )
        button.bind("<FocusOut>", lambda _event, b=button: b.configure(highlightthickness=0))
        button.variant = variant  # type: ignore[attr-defined]
        return button

    def _card(self, parent: tk.Misc, title: str, subtitle: str = "") -> tk.Frame:
        colors = self.colors
        outer = tk.Frame(parent, bg=colors["border"], padx=1, pady=1)
        outer.pack(fill="x", pady=(0, SPACING["md"]))
        inner = tk.Frame(outer, bg=colors["card"], padx=SPACING["lg"], pady=SPACING["md"])
        inner.pack(fill="x")
        tk.Label(
            inner,
            text=title,
            bg=colors["card"],
            fg=colors["text"],
            font=(self.theme.ui_font, 12, "bold"),
            anchor="w",
        ).pack(anchor="w")
        if subtitle:
            label = tk.Label(
                inner,
                text=subtitle,
                bg=colors["card"],
                fg=colors["muted"],
                font=(self.theme.ui_font, 11),
                justify="left",
                anchor="w",
                wraplength=560,
            )
            label.pack(fill="x", anchor="w", pady=(SPACING["xs"], SPACING["sm"]))
            self._wrap_labels.append(label)
        return inner

    def _row(
        self, parent: tk.Misc, label: str, factory: Callable[[tk.Misc], tk.Misc]
    ) -> tk.Misc:
        colors = self.colors
        row = tk.Frame(parent, bg=colors["card"])
        row.pack(fill="x", pady=(0, SPACING["xs"]))
        tk.Label(
            row,
            text=label,
            bg=colors["card"],
            fg=colors["text"],
            font=(self.theme.ui_font, 11),
            width=25,
            anchor="w",
        ).pack(side="left")
        widget = factory(row)
        widget.pack(side="left", fill="x", expand=True)
        return widget

    def _banner(self, parent: tk.Misc) -> tk.Frame:
        frame = tk.Frame(parent, bg=self.colors["card_alt"])
        label = tk.Label(
            frame,
            text=f"{t('wizard_ui.model.banner')}\n{t('wizard_ui.model.hint')}",
            bg=self.colors["card_alt"],
            fg=self.colors["recording"],
            font=(self.theme.ui_font, 11),
            justify="left",
            anchor="w",
            wraplength=520,
        )
        label.pack(side="left", fill="x", expand=True)
        self._wrap_labels.append(label)
        button = self._button(
            frame, t("button.download_model"), self._download_model, variant="primary"
        )
        button.pack(side="left", padx=(SPACING["sm"], 0))
        return frame

    def _step_icon(self, parent: tk.Misc, key: str) -> tk.Canvas:
        """Маленькая линейная иконка шага; без emoji и внешних ассетов."""
        color = self.colors["sidebar_muted"]
        canvas = tk.Canvas(parent, width=18, height=18, bg=self.colors["sidebar"], highlightthickness=0, bd=0)
        if key == "welcome":
            canvas.create_oval(3, 3, 15, 15, outline=color, width=1)
            canvas.create_oval(7, 7, 11, 11, fill=color, outline=color)
        elif key == "hotkeys":
            canvas.create_rectangle(2, 5, 16, 14, outline=color, width=1)
            for x in (5, 9, 13):
                canvas.create_line(x, 8, x, 8, fill=color, width=2)
        elif key == "microphone":
            canvas.create_oval(6, 2, 12, 10, outline=color, width=1)
            canvas.create_arc(3, 6, 15, 15, start=200, extent=140, style="arc", outline=color)
            canvas.create_line(9, 15, 9, 17, fill=color)
        elif key == "clipboard":
            canvas.create_rectangle(4, 3, 14, 16, outline=color, width=1)
            canvas.create_rectangle(6, 1, 12, 4, outline=color, width=1)
            canvas.create_line(6, 8, 12, 8, fill=color)
            canvas.create_line(6, 11, 12, 11, fill=color)
        elif key == "autostart":
            canvas.create_arc(3, 3, 15, 15, start=30, extent=300, style="arc", outline=color)
            canvas.create_line(9, 1, 9, 9, fill=color, width=2)
        else:
            canvas.create_line(3, 9, 7, 13, fill=color, width=2)
            canvas.create_line(7, 13, 15, 4, fill=color, width=2)
        return canvas

    def _build(self) -> None:
        colors = self.colors
        shell = ttk.Frame(self.window, style="TFrame")
        shell.pack(fill="both", expand=True)

        rail = tk.Frame(shell, bg=colors["sidebar"], width=RAIL_WIDTH)
        rail.pack(side="left", fill="y")
        rail.pack_propagate(False)
        tk.Frame(rail, bg=colors["border"], width=1).pack(side="right", fill="y")

        brand = tk.Frame(rail, bg=colors["sidebar"], padx=SPACING["lg"], pady=SPACING["lg"])
        brand.pack(fill="x")
        self._brand_photo = None
        try:
            logo_path = PROJECT_ROOT / "assets" / "app_icon_64.png"
            target = max(22, round(28 * self._scale))
            with Image.open(logo_path) as source:
                logo_image = source.convert("RGBA").resize(
                    (target, target), Image.Resampling.LANCZOS
                )
            self._brand_photo = ImageTk.PhotoImage(logo_image)
            tk.Label(
                brand,
                image=self._brand_photo,
                bg=colors["sidebar"],
                bd=0,
                highlightthickness=0,
            ).pack(side="left")
        except (OSError, ValueError):
            tk.Label(
                brand,
                text="●",
                bg=colors["sidebar"],
                fg=colors["accent"],
                font=(self.theme.ui_font, 14),
            ).pack(side="left")
        tk.Label(
            brand,
            text=" GovoRun",
            bg=colors["sidebar"],
            fg=colors["sidebar_text"],
            font=(self.theme.ui_font, 14, "bold"),
        ).pack(side="left")
        tk.Label(
            rail,
            text=t("app.tagline"),
            bg=colors["sidebar"],
            fg=colors["sidebar_muted"],
            font=(self.theme.ui_font, 10),
            anchor="w",
        ).pack(fill="x", padx=SPACING["lg"], pady=(0, SPACING["md"]))
        tk.Frame(rail, bg=colors["border"], height=1).pack(
            fill="x", padx=SPACING["lg"], pady=(0, SPACING["lg"])
        )

        self.progress_var = tk.StringVar(value=progress_text(self.state))
        tk.Label(
            rail,
            textvariable=self.progress_var,
            bg=colors["sidebar"],
            fg=colors["sidebar_muted"],
            font=(self.theme.ui_font, 10, "bold"),
            anchor="w",
        ).pack(fill="x", padx=SPACING["lg"], pady=(0, SPACING["sm"]))

        for index, step in enumerate(STEPS):
            item = tk.Frame(rail, bg=colors["sidebar"])
            item.pack(fill="x", padx=SPACING["sm"], pady=(0, SPACING["xs"]))
            bar = tk.Frame(item, bg=colors["sidebar"], width=3)
            bar.pack(side="left", fill="y")
            icon = self._step_icon(item, step.key)
            icon.pack(side="left", padx=(SPACING["sm"], 0))
            button = self._button(
                item,
                t(f"wizard_ui.rail.{step.key}"),
                lambda idx=index: self.go_to(idx),
            )
            button.pack(side="left", fill="x", expand=True, pady=SPACING["xs"])
            self._rail_buttons.append(button)
            self._rail_bars.append(bar)
            self._rail_items.append(item)
            self._rail_icons.append(icon)

        tk.Label(
            rail,
            text=t("wizard_ui.footer.hint"),
            bg=colors["sidebar"],
            fg=colors["sidebar_muted"],
            font=(self.theme.ui_font, 10),
            anchor="w",
        ).pack(side="bottom", fill="x", padx=SPACING["lg"], pady=SPACING["lg"])

        self.content = ttk.Frame(shell, style="TFrame", padding=(CONTENT_PADDING, SPACING["lg"]))
        self.content.pack(side="left", fill="both", expand=True)
        self.content.bind("<Configure>", lambda _event: self._update_wrap())

        progress = tk.Frame(self.content, bg=colors["bg"])
        progress.pack(fill="x", pady=(0, SPACING["md"]))
        self.progress_canvas = tk.Canvas(
            progress,
            height=6,
            bg=colors["border"],
            highlightthickness=0,
            bd=0,
        )
        self.progress_canvas.pack(fill="x", expand=True, side="left")
        self.progress_canvas.bind("<Configure>", lambda _e: self._paint_progress())
        self.progress_caption = tk.Label(
            progress,
            textvariable=self.progress_var,
            bg=colors["bg"],
            fg=colors["muted"],
            font=(self.theme.ui_font, 10),
            padx=SPACING["sm"],
        )
        self.progress_caption.pack(side="right")
        self._progress_fill = None

        header = tk.Frame(self.content, bg=colors["bg"])
        header.pack(fill="x", pady=(0, SPACING["lg"]))
        self.header = header
        self.title_var = tk.StringVar(value=t(self.state.step.title_key))
        tk.Label(
            header,
            textvariable=self.title_var,
            bg=colors["bg"],
            fg=colors["text"],
            font=(self.theme.ui_font, 22, "bold"),
            anchor="w",
        ).pack(anchor="w")
        self.subtitle_var = tk.StringVar(value=t(f"wizard_ui.desc.{self.state.step.key}"))
        subtitle = tk.Label(
            header,
            textvariable=self.subtitle_var,
            bg=colors["bg"],
            fg=colors["status_text"],
            font=(self.theme.ui_font, 12),
            justify="left",
            anchor="w",
            wraplength=560,
        )
        subtitle.pack(fill="x", anchor="w", pady=(SPACING["xs"], 0))
        self._wrap_labels.append(subtitle)

        self._build_footer()
        stack_wrap = tk.Frame(self.content, bg=colors["bg"])
        stack_wrap.pack(fill="both", expand=True)
        self.pages_canvas = tk.Canvas(
            stack_wrap,
            bg=colors["bg"],
            bd=0,
            highlightthickness=0,
        )
        self.pages_scrollbar = ttk.Scrollbar(
            stack_wrap, orient="vertical", command=self.pages_canvas.yview
        )
        self.pages_canvas.configure(yscrollcommand=self.pages_scrollbar.set)
        self.pages_canvas.pack(side="left", fill="both", expand=True)
        self.stack = ttk.Frame(self.pages_canvas, style="TFrame")
        self._stack_window = self.pages_canvas.create_window(
            (0, 0), window=self.stack, anchor="nw"
        )
        self.stack.grid_rowconfigure(0, weight=1)
        self.stack.grid_columnconfigure(0, weight=1)
        for step in STEPS:
            page = tk.Frame(self.stack, bg=colors["bg"])
            page.grid(row=0, column=0, sticky="nsew")
            self.pages[step.key] = page
        self.stack.bind(
            "<Configure>",
            lambda _e: (
                self.pages_canvas.configure(
                    scrollregion=self.pages_canvas.bbox("all")
                ),
                self._update_pages_scrollbar(),
            ),
        )
        self.pages_canvas.bind(
            "<Configure>",
            lambda e: (
                self.pages_canvas.itemconfigure(self._stack_window, width=e.width),
                self._update_pages_scrollbar(),
            ),
        )
        self.pages_canvas.bind(
            "<MouseWheel>",
            lambda e: self.pages_canvas.yview_scroll(
                -1 if e.delta > 0 else 1, "units"
            ),
        )

        self._build_welcome()
        self._build_hotkeys()
        self._build_microphone()
        self._build_clipboard()
        self._build_autostart()
        self._build_done()

    def _build_welcome(self) -> None:
        page = self.pages["welcome"]
        self.welcome_banner = self._banner(page)
        hero = tk.Frame(page, bg=self.colors["bg"])
        hero.pack(fill="x", pady=(0, SPACING["md"]))
        try:
            image = tk.PhotoImage(file=str(PROJECT_ROOT / "assets" / "app_icon_64.png"))
            self._hero_image = image
            tk.Label(hero, image=image, bg=self.colors["bg"]).pack(side="left", padx=(0, SPACING["md"]))
        except Exception:  # noqa: BLE001 — без ассета мастер остаётся рабочим
            self._hero_image = None
        headline = tk.Label(
            hero,
            text=t("wizard_ui.welcome.headline"),
            bg=self.colors["bg"],
            fg=self.colors["text"],
            font=(self.theme.ui_font, 18, "bold"),
            anchor="w",
            justify="left",
            wraplength=400,
        )
        headline.pack(side="left", fill="x", expand=True)
        self._wrap_labels.append(headline)
        intro = tk.Label(
            page,
            text=t("wizard_ui.welcome.sub"),
            bg=self.colors["bg"],
            fg=self.colors["muted"],
            font=(self.theme.ui_font, 12),
            anchor="w",
            justify="left",
            wraplength=560,
        )
        intro.pack(fill="x", anchor="w", pady=(0, SPACING["md"]))
        self._wrap_labels.append(intro)
        cards = tk.Frame(page, bg=self.colors["bg"])
        cards.pack(fill="x", pady=(0, SPACING["sm"]))
        for index, key in enumerate(
            (
                "wizard_ui.welcome.hotkey",
                "wizard_ui.welcome.privacy",
                "wizard_ui.welcome.offline",
            )
        ):
            cards.grid_columnconfigure(index, weight=1, uniform="welcome")
            card = self._welcome_card(
                cards,
                f"0{index + 1}",
                t(key),
                t(f"{key}.sub"),
            )
            card.grid(
                row=0,
                column=index,
                sticky="nsew",
                padx=(0 if index == 0 else SPACING["sm"], 0),
            )
        cards.grid_rowconfigure(0, weight=1)

    def _welcome_card(
        self, parent: tk.Misc, number: str, title: str, text: str
    ) -> tk.Frame:
        """Компактная карточка welcome: три колонки, без прокрутки страницы."""
        colors = self.colors
        outer = tk.Frame(parent, bg=colors["border"], padx=1, pady=1)
        inner = tk.Frame(outer, bg=colors["card"], padx=SPACING["sm"], pady=SPACING["sm"])
        inner.pack(fill="both", expand=True)
        head = tk.Frame(inner, bg=colors["card"])
        head.pack(fill="x")
        icon = tk.Canvas(
            head, width=22, height=22, bg=colors["card"], highlightthickness=0, bd=0
        )
        icon.pack(side="left", padx=(0, 6))
        accent = colors["accent"]
        if number == "01":
            icon.create_oval(2, 4, 20, 18, outline=accent, width=1)
            icon.create_text(11, 11, text="RU", fill=accent, font=(self.theme.ui_font, 7, "bold"))
        elif number == "02":
            icon.create_polygon(11, 2, 20, 6, 18, 17, 11, 21, 4, 17, 2, 6, outline=accent, fill="", width=1)
            icon.create_line(7, 11, 10, 14, 16, 7, fill=accent, width=1)
        else:
            icon.create_oval(5, 9, 20, 18, outline=accent, width=1)
            icon.create_oval(2, 12, 10, 19, outline=accent, width=1)
            icon.create_line(3, 3, 20, 20, fill=accent, width=1)
        tk.Label(
            head,
            text=title,
            bg=colors["card"],
            fg=colors["text"],
            font=(self.theme.ui_font, 11, "bold"),
            anchor="w",
            justify="left",
            wraplength=self._px(120),
        ).pack(side="left", fill="x", expand=True)
        body = tk.Label(
            inner,
            text=text,
            bg=colors["card"],
            fg=colors["muted"],
            font=(self.theme.ui_font, 10),
            anchor="w",
            justify="left",
            wraplength=self._px(145),
        )
        body.pack(fill="x", anchor="w", pady=(6, 0))
        return outer

    def _build_hotkeys(self) -> None:
        page = self.pages["hotkeys"]
        card = self._card(page, t("wizard_ui.hotkeys.card"), t("wizard_ui.hotkeys.hint"))
        c = self.colors
        font = (self.theme.ui_font, 10)
        self.hotkey_key_var = tk.StringVar(value="f9")
        self.mouse_var = tk.StringVar(value=t("wizard_ui.hotkeys.mouse_none"))
        self.mode_var = tk.StringVar(value="hold")
        self.mode_hint_var = tk.StringVar(value=t("wizard_ui.hotkeys.hold_hint"))
        self._last_key_hotkey = "f9"

        tk.Label(
            card,
            text=t("wizard_ui.hotkeys.key"),
            bg=c["card"],
            fg=c["text"],
            font=(self.theme.ui_font, 11, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, 4))
        key_row = tk.Frame(card, bg=c["card"])
        key_row.pack(fill="x", pady=(0, SPACING["sm"]))
        self.key_field = Field(
            key_row,
            colors=c,
            font=font,
            textvariable=self.hotkey_key_var,
            state="readonly",
            width=14,
        )
        self.key_field.pack(side="left", fill="x", expand=True)
        self._button(
            key_row,
            t("wizard_ui.hotkeys.capture"),
            lambda: self._capture_hotkey("push_to_talk"),
            "secondary",
        ).pack(side="left", padx=(SPACING["sm"], 0))

        tk.Label(
            card,
            text=t("wizard_ui.hotkeys.mouse"),
            bg=c["card"],
            fg=c["text"],
            font=(self.theme.ui_font, 11, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, 4))
        self.mouse_select = Select(
            card,
            colors=c,
            font=font,
            values=(
                t("wizard_ui.hotkeys.mouse_none"),
                t("wizard_ui.hotkeys.mouse_back"),
                t("wizard_ui.hotkeys.mouse_forward"),
                t("wizard_ui.hotkeys.mouse_middle"),
            ),
            variable=self.mouse_var,
            on_change=self._on_mouse_choice,
        )
        self.mouse_select.pack(fill="x", pady=(0, SPACING["sm"]))

        tk.Label(
            card,
            text=t("wizard_ui.hotkeys.mode"),
            bg=c["card"],
            fg=c["text"],
            font=(self.theme.ui_font, 11, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, 4))
        self.mode_control = Segmented(
            card,
            colors=c,
            font=font,
            options=(
                ("hold", t("wizard_ui.hotkeys.mode_hold")),
                ("toggle", t("wizard_ui.hotkeys.mode_toggle")),
            ),
            variable=self.mode_var,
            on_change=self._on_mode_choice,
        )
        self.mode_control.pack(fill="x", pady=(0, SPACING["xs"]))
        tk.Label(
            card,
            textvariable=self.mode_hint_var,
            bg=c["card"],
            fg=c["muted"],
            font=(self.theme.ui_font, 10),
            anchor="w",
            justify="left",
            wraplength=520,
        ).pack(fill="x", pady=(0, SPACING["sm"]))
        tk.Label(
            card,
            text="Остальные действия и точные комбинации — в настройках GovoRun.",
            bg=c["card"],
            fg=c["muted"],
            font=(self.theme.ui_font, 10),
            anchor="w",
            wraplength=520,
        ).pack(fill="x", anchor="w")

    def _on_mouse_choice(self, label: str) -> None:
        mapping = {
            t("wizard_ui.hotkeys.mouse_back"): "mouse_x1",
            t("wizard_ui.hotkeys.mouse_forward"): "mouse_x2",
            t("wizard_ui.hotkeys.mouse_middle"): "mouse_middle",
        }
        value = mapping.get(label)
        if value is None:
            value = None
        elif value in ("mouse_x1", "mouse_x2", "mouse_middle"):
            current = str(self.state.draft.push_to_talk or "")
            if current in ("mouse_x1", "mouse_x2", "mouse_middle"):
                self.state.draft.push_to_talk = self._last_key_hotkey or "f9"
        self.state.draft.push_to_talk_alt = value
        self._sync_hotkeys()
        self._render()
        self._set_status(t("wizard_ui.hotkeys.ok"))

    def _on_mode_choice(self, value: str) -> None:
        if value == "toggle":
            if not self.state.draft.toggle:
                self.state.draft.toggle = "ctrl+alt+space"
            self.mode_hint_var.set(t("wizard_ui.hotkeys.toggle_hint"))
        else:
            self.state.draft.toggle = None
            self.mode_hint_var.set(t("wizard_ui.hotkeys.hold_hint"))
        self._sync_hotkeys()
        self._render()

    def _build_microphone(self) -> None:
        page = self.pages["microphone"]
        card = self._card(
            page, t("wizard_ui.mic.card"), t("wizard_ui.mic.note")
        )
        self.devices = audio_devices()
        labels = [item[0] for item in self.devices]
        selected = 0
        draft = self.state.draft
        for index, (_label, name, hostapi) in enumerate(self.devices):
            if name == (draft.audio_device or "") and hostapi == (
                draft.audio_device_hostapi or ""
            ):
                selected = index
                break
        self.device_var = tk.StringVar(value=labels[selected] if labels else "")
        self.device_select = Select(
            card,
            colors=self.colors,
            font=(self.theme.ui_font, 11),
            values=labels,
            variable=self.device_var,
            on_change=lambda _value: self._on_device(),
        )
        self.device_select.pack(fill="x", pady=(0, SPACING["sm"]))

        self.level_canvas = tk.Canvas(
            card,
            height=10,
            bg=self.colors["card_alt"],
            highlightthickness=0,
            bd=0,
        )
        self.level_canvas.pack(fill="x", pady=(0, SPACING["xs"]))
        self.level_fill = None
        self.mic_status_var = tk.StringVar(value=self.mic_message)
        label = tk.Label(
            card,
            textvariable=self.mic_status_var,
            bg=self.colors["card_alt"],
            fg=self.colors["muted"],
            font=(self.theme.ui_font, 11),
            justify="left",
            anchor="w",
            wraplength=560,
        )
        label.pack(fill="x", anchor="w", pady=(SPACING["xs"], 0))
        self.mic_status_label = label
        self._wrap_labels.append(label)

    def _build_clipboard(self) -> None:
        page = self.pages["clipboard"]
        card = self._card(page, t("wizard_ui.clipboard.card"), t("wizard.sub.clipboard"))
        tk.Label(
            card,
            text=t("wizard_ui.clipboard.hint"),
            bg=self.colors["card"],
            fg=self.colors["muted"],
            font=(self.theme.ui_font, 11),
            justify="left",
            anchor="w",
            wraplength=520,
        ).pack(fill="x", anchor="w", pady=(0, SPACING["sm"]))
        self.clipboard_vars: dict[str, tk.StringVar] = {}
        for key, title in (
            ("history", t("wizard_ui.clipboard.history")),
            ("cloud", t("wizard_ui.clipboard.cloud")),
        ):
            variable = tk.StringVar()
            self.clipboard_vars[key] = variable
            self._row(
                card,
                title,
                lambda parent, var=variable: tk.Label(
                    parent,
                    textvariable=var,
                    bg=self.colors["card"],
                    fg=self.colors["text"],
                    font=(self.theme.ui_font, 11),
                    anchor="w",
                ),
            )
        self.clipboard_notice = tk.Label(
            card,
            bg=self.colors["card_alt"],
            fg=self.colors["muted"],
            font=(self.theme.ui_font, 11),
            justify="left",
            anchor="w",
            wraplength=560,
        )
        self.clipboard_notice.pack(fill="x", anchor="w", pady=(SPACING["sm"], 0))
        self._wrap_labels.append(self.clipboard_notice)
        self._button(
            card,
            t("wizard_ui.clipboard.open"),
            self._open_clipboard_settings,
            "secondary",
        ).pack(anchor="w", pady=(SPACING["sm"], 0))

    def _build_autostart(self) -> None:
        page = self.pages["autostart"]
        card = self._card(page, t("wizard_ui.autostart.card"), t("wizard_ui.autostart.note"))
        self.autostart_var = tk.BooleanVar(value=self.autostart_requested)
        check = tk.Checkbutton(
            card,
            text=t("check.autostart"),
            variable=self.autostart_var,
            command=self._on_autostart,
            bg=self.colors["card"],
            fg=self.colors["text"],
            activebackground=self.colors["card"],
            selectcolor=self.colors["card_alt"],
            font=(self.theme.ui_font, 11),
            anchor="w",
            justify="left",
        )
        check.pack(fill="x", pady=(SPACING["sm"], 0))
        tk.Label(
            card,
            text=t("wizard.autostart.hint"),
            bg=self.colors["card"],
            fg=self.colors["muted"],
            font=(self.theme.ui_font, 10),
            anchor="w",
            wraplength=560,
        ).pack(fill="x", anchor="w", pady=(SPACING["xs"], 0))

        self.desktop_var = tk.BooleanVar(value=self.desktop_requested)
        desktop_check = tk.Checkbutton(
            card,
            text=t("check.desktop_shortcut"),
            variable=self.desktop_var,
            command=self._on_desktop,
            bg=self.colors["card"],
            fg=self.colors["text"],
            activebackground=self.colors["card"],
            selectcolor=self.colors["card_alt"],
            font=(self.theme.ui_font, 11),
            anchor="w",
            justify="left",
        )
        desktop_check.pack(fill="x", pady=(SPACING["md"], 0))
        tk.Label(
            card,
            text=t("wizard.desktop.hint"),
            bg=self.colors["card"],
            fg=self.colors["muted"],
            font=(self.theme.ui_font, 10),
            anchor="w",
            wraplength=560,
        ).pack(fill="x", anchor="w", pady=(SPACING["xs"], 0))

    def _build_done(self) -> None:
        page = self.pages["done"]
        self.done_banner = self._banner(page)
        card = self._card(page, t("wizard_ui.done.card"), t("wizard_ui.done.note"))
        self.summary_vars: list[tk.StringVar] = []
        targets = ("hotkeys", "microphone", "autostart", "autostart", "clipboard")
        for index, (_label, _value) in enumerate(
            summary_rows(
                self.state,
                clipboard_warning=clipboard_risk(self.clipboard_history, self.clipboard_cloud),
                autostart_requested=self.autostart_requested,
                desktop_requested=self.desktop_requested,
            )
        ):
            variable = tk.StringVar()
            self.summary_vars.append(variable)

            def factory(
                parent: tk.Misc,
                var: tk.StringVar = variable,
                target: str = targets[index] if index < len(targets) else "welcome",
            ) -> tk.Misc:
                holder = tk.Frame(parent, bg=self.colors["card"])
                tk.Label(
                    holder,
                    textvariable=var,
                    bg=self.colors["card"],
                    fg=self.colors["text"],
                    font=(self.theme.ui_font, 11, "bold"),
                    anchor="w",
                ).pack(side="left", fill="x", expand=True)
                self._button(
                    holder,
                    "Изменить",
                    lambda: self.go_to(
                        next(
                            (i for i, step in enumerate(STEPS) if step.key == target),
                            0,
                        )
                    ),
                    "secondary",
                ).pack(side="right")
                return holder

            self._row(card, _label, factory)

    def _on_terms(self) -> None:
        self.state.accepted_terms = bool(self.terms_var.get())
        self._render()

    def _open_disclaimer(self) -> None:
        path = resource_path("DISCLAIMER.md")
        if not path.is_file():
            self._set_status(t("status.legal_open_failed"), error=True)
            return
        try:
            os.startfile(str(path))  # noqa: S606 — Windows, пользовательский вызов
        except OSError:
            self._set_status(t("status.legal_open_failed"), error=True)
            return
        self._set_status(t("status.legal_opened"))

    def _build_footer(self) -> None:
        colors = self.colors
        footer = tk.Frame(self.content, bg=colors["card_alt"])
        footer.pack(fill="x", side="bottom", pady=(SPACING["md"], 0))
        tk.Frame(footer, bg=colors["border"], height=1).pack(fill="x")
        self.footer_row = tk.Frame(footer, bg=colors["card_alt"], pady=SPACING["sm"])
        self.footer_row.pack(fill="x", padx=SPACING["xs"])

        # Terms acceptance sits directly above the final "Done" button.
        self.terms_frame = tk.Frame(
            footer, bg=colors["card_alt"], padx=SPACING["md"], pady=SPACING["sm"]
        )
        self.terms_var = tk.BooleanVar(value=self.state.accepted_terms)
        self.terms_check = tk.Checkbutton(
            self.terms_frame,
            text=t("wizard_ui.done.accept"),
            variable=self.terms_var,
            command=self._on_terms,
            bg=colors["card_alt"],
            fg=colors["text"],
            activebackground=colors["card_alt"],
            activeforeground=colors["text"],
            selectcolor=colors["card_alt"],
            anchor="w",
            justify="left",
            font=(self.theme.ui_font, 12, "bold"),
            wraplength=self._px(480),
        )
        self.terms_check.pack(anchor="w", fill="x")
        self._wrap_labels.append(self.terms_check)
        terms_detail = tk.Frame(self.terms_frame, bg=colors["card_alt"])
        terms_detail.pack(fill="x", pady=(2, 0))
        tk.Label(
            terms_detail,
            text=t("wizard_ui.done.accept_hint"),
            bg=colors["card_alt"],
            fg=colors["muted"],
            font=(self.theme.ui_font, 10),
            anchor="w",
        ).pack(side="left")
        self._button(
            terms_detail,
            t("wizard_ui.done.accept_open"),
            self._open_disclaimer,
            "secondary",
        ).pack(side="left", padx=(SPACING["sm"], 0))
        self._terms_packed = False
        row = self.footer_row
        self.back_button = self._button(row, "", self.back, "secondary")
        self.back_button.pack(side="left")
        self._back_packed = True  # _render уберёт кнопку на первом шаге
        self.status_var = tk.StringVar(value="")
        self.status_label = tk.Label(
            row,
            textvariable=self.status_var,
            bg=colors["card_alt"],
            fg=colors["muted"],
            font=(self.theme.ui_font, 10),
            anchor="w",
            justify="left",
            wraplength=340,
        )
        self.status_label.pack(side="left", fill="x", expand=True, padx=(SPACING["md"], 0))
        self.next_button = self._button(row, "", self.next, "accent")
        self.next_button.pack(side="right")
        self.skip_button = self._button(row, "", self.skip, "ghost")
        self._skip_packed = False

    # ------------------------------------------------------------------ painting

    def _paint_button(self, button: tk.Button) -> None:
        colors = self.colors
        variant = getattr(button, "variant", "secondary")
        disabled = str(button.cget("state")) == "disabled"
        if disabled:
            button.configure(
                bg=colors["card_alt"],
                fg=colors["sidebar_muted"],
                activebackground=colors["card_alt"],
                activeforeground=colors["sidebar_muted"],
                disabledforeground=colors["sidebar_muted"],
            )
        elif variant == "accent":
            button.configure(
                bg=colors["accent"],
                fg="#FFFFFF",
                activebackground=colors["accent_hover"],
                activeforeground="#FFFFFF",
                disabledforeground=colors["sidebar_muted"],
            )
        elif variant == "ghost":
            button.configure(
                bg=colors["card_alt"],
                fg=colors["sidebar_muted"],
                activebackground=colors["card_alt"],
                activeforeground=colors["text"],
                disabledforeground=colors["sidebar_muted"],
            )
        else:
            button.configure(
                bg=colors["card"],
                fg=colors["text"],
                activebackground=colors["sidebar_hover"],
                activeforeground=colors["text"],
                disabledforeground=colors["sidebar_muted"],
                bd=1,
                relief="solid",
            )

    def _paint_rail(self) -> None:
        colors = self.colors
        for index, (item, bar, button) in enumerate(
            zip(self._rail_items, self._rail_bars, self._rail_buttons)
        ):
            status = step_state(self.state, index)
            item.configure(bg=colors["sidebar"])
            if status == STEP_ACTIVE:
                bar.configure(bg=colors["sidebar_active_bar"])
                button.configure(
                    bg=colors["sidebar_active"],
                    fg=colors["sidebar_active_text"],
                    activebackground=colors["sidebar_active"],
                    activeforeground=colors["sidebar_active_text"],
                    state="normal",
                )
            elif status == STEP_DONE:
                bar.configure(bg=colors["accent"])
                button.configure(
                    bg=colors["sidebar"],
                    fg=colors["sidebar_text"],
                    activebackground=colors["sidebar_hover"],
                    activeforeground=colors["sidebar_text"],
                    state="normal",
                )
            else:
                bar.configure(bg=colors["sidebar"])
                button.configure(
                    bg=colors["sidebar"],
                    fg=colors["sidebar_muted"],
                    activebackground=colors["sidebar"],
                    activeforeground=colors["sidebar_muted"],
                    state="disabled",
                )
            button.configure(
                bd=0,
                relief="flat",
                font=(self.theme.ui_font, 11),
                disabledforeground=colors["sidebar_muted"],
            )

    def _px(self, value: int) -> int:
        """Пиксельный размер с учётом DPI мастера."""
        return max(1, int(round(int(value) * getattr(self, "_scale", 1.0))))

    def _update_wrap(self) -> None:
        width = self.content.winfo_width()
        if width <= 1:
            return
        wrap = max(
            MIN_WRAP_WIDTH,
            width - 2 * CONTENT_PADDING - 2 * (SPACING["lg"] + 1) - SPACING["md"],
        )
        for label in self._wrap_labels:
            label.configure(wraplength=wrap)
        if hasattr(self, "terms_check"):
            self.terms_check.configure(
                wraplength=min(wrap, self._px(560))
            )

    def _set_status(self, message: str, *, error: bool = False) -> None:
        if self._destroyed:
            return
        self.status_var.set(message)
        self.status_label.configure(
            fg=self.colors["recording"] if error else self.colors["muted"]
        )

    def _update_pages_scrollbar(self) -> None:
        """Показывать scrollbar только когда контент шага не помещается."""
        canvas = getattr(self, "pages_canvas", None)
        if canvas is None:
            return
        region = canvas.bbox("all")
        page = self.pages.get(self.state.step.key)
        content_height = page.winfo_reqheight() if page is not None else 0
        needed = bool(region) and needs_pages_scrollbar(
            content_height, canvas.winfo_height()
        )
        if needed:
            if not self.pages_scrollbar.winfo_ismapped():
                self.pages_scrollbar.pack(side="right", fill="y")
        elif self.pages_scrollbar.winfo_ismapped():
            self.pages_scrollbar.pack_forget()

    def _paint_progress(self) -> None:
        """Нарисовать заполнение полосы прогресса без ttk-артефактов."""
        canvas = getattr(self, "progress_canvas", None)
        if canvas is None:
            return
        width = max(1, int(canvas.winfo_width()))
        height = max(1, int(canvas.winfo_height()))
        canvas.delete("all")
        canvas.configure(bg=self.colors["border"])
        filled = int(width * (self.state.index + 1) / max(1, len(STEPS)))
        if filled > 0:
            canvas.create_rectangle(
                0, 0, filled, height, fill=self.colors["accent"], outline=""
            )

    def _render(self) -> None:
        step = self.state.step
        labels = button_labels(self.state)
        flags = navigation_flags(self.state)
        if step.key not in ("hotkeys", "microphone"):
            self._set_status("")
        self.progress_var.set(progress_text(self.state))
        self._paint_progress()
        self.pages_canvas.yview_moveto(0)
        self.title_var.set(t(step.title_key))
        self.subtitle_var.set(t(f"wizard_ui.desc.{step.key}"))
        for key, page in self.pages.items():
            if key == step.key:
                page.lift()

        if step.key == "microphone":
            self._start_live_meter()
        else:
            self._stop_live_meter()

        if step.key == "welcome":
            self._start_model_check()
        elif step.key == "hotkeys":
            self._sync_hotkeys()
            error = gate_error(self.state)
            if error:
                self._set_status(error, error=True)
        elif step.key == "microphone":
            self.mic_status_var.set(self.mic_message)
            self._set_status(self.mic_message, error=self.mic_status_error)
            color = (
                self.colors["accent"]
                if self.state.mic_ok
                else self.colors["recording"]
                if self.mic_status_error
                else self.colors["muted"]
            )
            self.mic_status_label.configure(fg=color)
        elif step.key == "clipboard":
            self._render_clipboard()
        elif step.key == "done":
            self._render_done()
            self._start_model_check()

        if step.key == "done":
            if not self._terms_packed:
                self.terms_frame.pack(
                    fill="x",
                    padx=SPACING["xs"],
                    pady=(SPACING["sm"], 0),
                    before=self.footer_row,
                )
                self._terms_packed = True
            self.terms_var.set(self.state.accepted_terms)
        elif self._terms_packed:
            self.terms_frame.pack_forget()
            self._terms_packed = False

        if back_visible(self.state):
            if not self._back_packed:
                # Вернуть кнопку на её место: Назад | статус | Далее.
                self.back_button.pack(side="left", before=self.status_label)
                self._back_packed = True
            self.back_button.configure(text=labels["back"] or "", state="normal")
        else:
            if self._back_packed:
                self.back_button.pack_forget()  # место не резервируется
                self._back_packed = False
            self.back_button.configure(text="", state="disabled")
        self.next_button.configure(
            text=labels["next"] or "", state="normal" if flags["next"] else "disabled"
        )
        if labels["skip"] and flags["skip"]:
            self.skip_button.configure(text=labels["skip"], state="normal")
            if not self._skip_packed:
                self.skip_button.pack(side="right", padx=(0, SPACING["sm"]))
                self._skip_packed = True
        else:
            if self._skip_packed:
                self.skip_button.pack_forget()
                self._skip_packed = False
            self.skip_button.configure(state="disabled")
        for button in (self.back_button, self.skip_button, self.next_button):
            self._paint_button(button)
        self._paint_rail()
        self._update_pages_scrollbar()
        self._update_wrap()

    # ------------------------------------------------------------------- hotkeys

    def _sync_hotkeys(self) -> None:
        draft = self.state.draft
        ptt = str(draft.push_to_talk or "")
        alt = str(draft.push_to_talk_alt or "")
        mouse_value = alt or (ptt if ptt in ("mouse_x1", "mouse_x2", "mouse_middle") else "")
        if mouse_value in ("mouse_x1", "mouse_x2", "mouse_middle"):
            label = {
                "mouse_x1": t("wizard_ui.hotkeys.mouse_back"),
                "mouse_x2": t("wizard_ui.hotkeys.mouse_forward"),
                "mouse_middle": t("wizard_ui.hotkeys.mouse_middle"),
            }[mouse_value]
            self.mouse_var.set(label)
        else:
            self.mouse_var.set(t("wizard_ui.hotkeys.mouse_none"))
        if ptt in ("mouse_x1", "mouse_x2", "mouse_middle"):
            self.hotkey_key_var.set("—")
        else:
            self.hotkey_key_var.set(ptt or "f9")
            if ptt:
                self._last_key_hotkey = ptt
        toggle = str(draft.toggle or "")
        if toggle:
            self.mode_var.set("toggle")
            self.mode_hint_var.set(t("wizard_ui.hotkeys.toggle_hint"))
        else:
            self.mode_var.set("hold")
            self.mode_hint_var.set(t("wizard_ui.hotkeys.hold_hint"))

    def _apply_hotkey(self, field: str, value: str) -> None:
        accepted, error = validate_candidate(field, value, self.state.draft)
        if error:
            self._set_status(error, error=True)
            self._sync_hotkeys()
            return
        setattr(self.state.draft, field, accepted)
        if field == "push_to_talk" and accepted not in ("mouse_x1", "mouse_x2", "mouse_middle"):
            self._last_key_hotkey = str(accepted)
            self.mouse_var.set(t("wizard_ui.hotkeys.mouse_none"))
        self._sync_hotkeys()
        self._render()
        self._set_status(t("wizard_ui.hotkeys.ok"))

    def _capture_hotkey(self, field: str) -> None:
        colors = self.colors
        dialog = tk.Toplevel(self.window)
        dialog.title(t("dialog.capture_title"))
        dialog.transient(self.window)
        dialog.resizable(False, False)
        dialog.configure(bg=colors["bg"])
        ttk.Label(
            dialog,
            text=t("capture.hint"),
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
                "control",
                "control_l",
                "control_r",
                "alt",
                "alt_l",
                "alt_r",
                "shift",
                "shift_l",
                "shift_r",
            }:
                return "break"
            candidate = canonical_hotkey(event.state, keysym, getattr(event, "keycode", None))
            if candidate is None:
                hint_var.set(
                    t("error.hotkey_unsupported").format(
                        value=_display_capture_key(
                            keysym, getattr(event, "keycode", None)
                        )
                    )
                )
                return "break"
            _accepted, error = validate_candidate(field, candidate, self.state.draft)
            if error:
                hint_var.set(error)
                return "break"
            dialog.destroy()
            self._apply_hotkey(field, candidate)
            return "break"

        dialog.bind("<KeyPress>", on_key)
        dialog.attributes("-topmost", True)
        dialog.update_idletasks()
        dialog.focus_force()
        try:
            dialog.grab_set()
        except tk.TclError:
            pass

    # ---------------------------------------------------------------- microphone

    def _start_live_meter(self) -> None:
        """Открыть короткий live-поток и показывать уровень в мастере."""
        self._stop_live_meter()
        if self._mic_testing or not self.devices:
            return
        match = next(
            (item for item in self.devices if item[0] == self.device_var.get()),
            self.devices[0],
        )
        _label, name, hostapi = match
        try:
            audio = AudioCapture(
                device=name or None,
                device_hostapi=hostapi or None,
                prefer_communication_device=True,
                max_record_seconds=5,
            )
            audio.open()
            audio.start()
            self._live_audio = audio
        except Exception as exc:  # noqa: BLE001 — нет устройства/разрешения
            self._live_audio = None
            self._set_status(
                t("wizard_ui.mic.error") + f": {type(exc).__name__}", error=True
            )
            return
        self._poll_live_meter()

    def _apply_mic_message(self, message: str | None, *, heard: bool = False) -> bool:
        """Обновить строку микрофона и футер только при смене текста.

        ``None`` означает «текст не менялся» — так ``mic_live_state`` держит
        последний «Слышно» без лишних вызовов каждые 80 мс.
        """
        if message is None:
            return False
        was_error = self.mic_status_error
        if heard:
            self.mic_status_error = False
        if message == self.mic_message and not (was_error and heard):
            return False
        self.mic_message = message
        self.mic_status_var.set(message)
        self._set_status(message, error=self.mic_status_error)
        return True

    def _poll_live_meter(self) -> None:
        audio = self._live_audio
        if audio is None:
            return
        try:
            peak = audio.last_peak_dbfs
            rms = audio.last_rms_dbfs
            self._paint_level(peak)
            now = time.monotonic()
            heard = mic_heard(peak)
            mic_ok, message = mic_live_state(
                peak, now, self._mic_sound_seen, self._mic_last_sound_at, rms
            )
            if heard:
                self._mic_sound_seen = True
                self._mic_last_sound_at = now
            changed = self._apply_mic_message(message, heard=heard)
            self.state.mic_ok = mic_ok
            if changed:
                self.mic_status_label.configure(
                    fg=self.colors["accent"] if self.state.mic_ok else self.colors["muted"]
                )
            if self.window.winfo_exists():
                self._live_job = self.window.after(80, self._poll_live_meter)
        except Exception:  # noqa: BLE001 — индикатор не должен ронять мастер
            self._stop_live_meter()

    def _paint_level(self, peak_dbfs: float) -> None:
        canvas = getattr(self, "level_canvas", None)
        if canvas is None:
            return
        width = max(1, canvas.winfo_width())
        height = max(1, canvas.winfo_height())
        canvas.delete("all")
        canvas.configure(bg=self.colors["card_alt"])
        if math.isfinite(peak_dbfs):
            ratio = min(1.0, max(0.0, (peak_dbfs + 60.0) / 60.0))
        else:
            ratio = 0.0
        if ratio > 0:
            canvas.create_rectangle(
                0, 0, int(width * ratio), height,
                fill=self.colors["accent"], outline="",
            )

    def _stop_live_meter(self) -> None:
        if self._live_job is not None:
            try:
                self.window.after_cancel(self._live_job)
            except Exception:  # noqa: BLE001
                pass
            self._live_job = None
        audio = self._live_audio
        self._live_audio = None
        if audio is not None:
            try:
                audio.stop()
            except Exception:  # noqa: BLE001
                pass
            try:
                audio.close()
            except Exception:  # noqa: BLE001
                pass

    def _on_device(self) -> None:
        label = self.device_var.get()
        match = next((item for item in self.devices if item[0] == label), None)
        if match is None:
            return
        _label, name, hostapi = match
        self.state.draft.audio_device = name or None
        self.state.draft.audio_device_hostapi = hostapi or None
        self.state.mic_ok = False
        self._mic_sound_seen = False
        self._mic_last_sound_at = 0.0
        self.mic_status_error = False
        self.mic_message = t("wizard_ui.mic.idle")
        self.mic_status_var.set(self.mic_message)
        self._render()

    def _test_mic(self) -> None:
        if self._mic_testing:
            return
        self._stop_live_meter()
        self._mic_testing = True
        self.mic_button.configure(state="disabled")
        self._paint_button(self.mic_button)
        self._set_status(t("wizard_ui.mic.checking"))
        device = self.state.draft.audio_device
        hostapi = self.state.draft.audio_device_hostapi

        def worker() -> None:
            try:
                run_mic_test(
                    device=device,
                    device_hostapi=hostapi,
                    seconds=MIC_SECONDS,
                    after=self.window.after,
                    on_done=self._apply_mic_result,
                )
            except Exception:  # noqa: BLE001 — поток не должен ронять Tk
                try:
                    self.window.after(0, self._mic_failed)
                except tk.TclError:
                    pass

        threading.Thread(target=worker, daemon=True).start()

    def _mic_failed(self) -> None:
        self._mic_testing = False
        self.state.mic_ok = False
        self.mic_status_error = True
        self.mic_message = t("wizard.mic.error")
        self.mic_status_var.set(self.mic_message)
        self.mic_button.configure(state="normal")
        self._paint_button(self.mic_button)
        self._set_status(self.mic_message, error=True)
        self._render()

    def _apply_mic_result(self, result: Any) -> None:
        if self._destroyed:
            return
        ok, message = mic_outcome(result)
        self._mic_testing = False
        self.state.mic_ok = ok
        self.mic_status_error = not ok
        self.mic_message = message
        self.mic_status_var.set(message)
        self.mic_status_label.configure(
            fg=self.colors["accent"] if ok else self.colors["recording"]
        )
        self.mic_button.configure(state="normal")
        self._paint_button(self.mic_button)
        self._set_status(message, error=not ok)
        self._render()

    # ----------------------------------------------------------------- clipboard

    def _render_clipboard(self) -> None:
        unknown = self.clipboard_history is None or self.clipboard_cloud is None
        self.clipboard_vars["history"].set(
            clipboard_value_text(self.clipboard_history)
        )
        self.clipboard_vars["cloud"].set(clipboard_value_text(self.clipboard_cloud))
        if unknown:
            self.clipboard_notice.configure(
                text=t("wizard_ui.clipboard.manual"),
                fg=self.colors["muted"],
            )
            return
        risk = clipboard_risk(self.clipboard_history, self.clipboard_cloud)
        text = t("wizard.clipboard.warning") if risk else t("wizard_ui.clipboard.safe")
        if risk:
            text = f"{text}\n{t('wizard.clipboard.hint')}"
        self.clipboard_notice.configure(
            text=text,
            fg=self.colors["recording"] if risk else self.colors["accent"],
        )

    def _open_clipboard_settings(self) -> None:
        try:
            os.startfile("ms-settings:clipboard")  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 — Windows может запретить переход
            self._set_status(
                t("wizard_ui.clipboard.open_failed").format(error=type(exc).__name__),
                error=True,
            )

    # ----------------------------------------------------------------- autostart

    def _on_autostart(self) -> None:
        self.autostart_requested = bool(self.autostart_var.get())
        self._set_status(t("wizard_ui.autostart.note"))

    def _on_desktop(self) -> None:
        self.desktop_requested = bool(self.desktop_var.get())
        self._set_status(t("wizard_ui.autostart.note"))

    # ---------------------------------------------------------------------- done

    def _render_done(self) -> None:
        rows = summary_rows(
            self.state,
            clipboard_warning=clipboard_risk(self.clipboard_history, self.clipboard_cloud),
            autostart_requested=self.autostart_requested,
            desktop_requested=self.desktop_requested,
        )
        for variable, (_label, value) in zip(self.summary_vars, rows):
            variable.set(value)

    def _apply_model_result(self, missing: bool) -> None:
        if self._destroyed:
            return
        self._model_missing = missing
        for banner in (self.welcome_banner, self.done_banner):
            if missing:
                banner.pack(fill="x", pady=(0, SPACING["md"]))
            else:
                banner.pack_forget()

    def _download_model(self) -> None:
        """Явная загрузка из баннера; после успеха повторить проверку модели."""
        from ui.model_download_dialog import open_model_download_dialog

        try:
            downloaded = open_model_download_dialog(self.window)
        except Exception:  # noqa: BLE001 — мастер не должен падать из-за диалога
            downloaded = False
        if downloaded and not self._destroyed:
            self._model_check_started = False
            self._start_model_check()

    def _start_model_check(self) -> None:
        if self._model_check_started:
            return
        self._model_check_started = True

        def worker() -> None:
            try:
                from scripts.check_model import check_model, default_model_dir

                missing = wizard.model_missing(check_model(default_model_dir(), quick=True))
            except Exception:  # noqa: BLE001 — отсутствие папки модели не роняет UI
                missing = True
            try:
                self.window.after(0, lambda: self._apply_model_result(missing))
            except tk.TclError:
                pass

        threading.Thread(target=worker, daemon=True).start()

    # --------------------------------------------------------------- navigation

    def go_to(self, index: int) -> None:
        """Вернуться к уже пройденному шагу; вперёд только через next/skip."""
        if index < 0 or index >= self.state.index:
            return
        while self.state.index > index:
            self.state.back()
        self._render()

    def show_section(self, key: str) -> None:
        """Прямой переход для launcher'а/скриншотов; обходит гейты."""
        index = next((i for i, step in enumerate(STEPS) if step.key == key), None)
        if index is None:
            return
        self.state.index = index
        self._render()

    def back(self) -> None:
        self.state.back()
        self._render()

    def skip(self) -> None:
        self.state.skip()
        self._render()

    def next(self) -> None:
        if self.state.is_last:
            if not self.state.accepted_terms:
                self._set_status(t("wizard.error.accept_required"), error=True)
                return
            self._finish()
            return
        self.state.next()
        self._render()

    def _finish(self) -> None:
        if not self.state.accepted_terms:
            self._set_status(t("wizard.error.accept_required"), error=True)
            return
        try:
            result = wizard.finish(
                self.state.settings,
                self.state.draft,
                terms_accepted=True,
            )
        except Exception as exc:  # noqa: BLE001 — окно остаётся открытым
            self._set_status(
                t("wizard_ui.status.save_failed").format(error=type(exc).__name__),
                error=True,
            )
            return
        try:
            settings_model.autostart_apply(bool(self.autostart_requested))
        except Exception:  # noqa: BLE001 — сохранённый конфиг уже записан
            self._set_status(t("wizard_ui.status.autostart_failed"), error=True)
        try:
            shortcuts.set_desktop(bool(self.desktop_requested))
        except Exception:  # noqa: BLE001 — ярлык не должен блокировать финиш
            self._set_status(t("wizard_ui.status.autostart_failed"), error=True)
        _notify(self.on_done, result)
        self.destroy()

    # ------------------------------------------------------------- window life

    def show(self) -> None:
        self.window.geometry(getattr(self, "_window_geometry", WINDOW_GEOMETRY))
        self.window.deiconify()
        self.window.lift()
        try:
            self.window.focus_force()
        except tk.TclError:
            pass

    def hide(self) -> None:
        self.window.withdraw()

    def request_close(self) -> None:
        """Escape/крестик: уведомить on_close, иначе закрыть только это окно."""
        if not _notify(self.on_close, self.state):
            self.destroy()

    def destroy(self) -> None:
        self._destroyed = True
        self._stop_live_meter()
        try:
            if self.window.winfo_exists():
                self.window.destroy()
        except tk.TclError:
            pass


def open_wizard(
    parent: tk.Misc | None = None,
    *,
    settings: dict[str, Any] | None = None,
    on_done: Callable[..., Any] | None = None,
    on_close: Callable[..., Any] | None = None,
) -> WizardWindow:
    """Создать и показать WizardWindow; callback'и не знают про Tk-виджеты."""
    window = WizardWindow(parent, settings=settings, on_done=on_done, on_close=on_close)
    window.show()
    return window
