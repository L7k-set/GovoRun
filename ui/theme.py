"""Тема GovoRun: sv-ttk + небольшие design tokens для UI-спайка.

Модуль не создаёт Tk-root и не импортирует приложение: его можно тестировать
без дисплея. Все цвета/шрифты/отступы собраны здесь, чтобы Stage 6 не расползался
по случайным `fg=`/`font=` в окнах.
"""
from __future__ import annotations

import ctypes
import logging
from dataclasses import dataclass
from typing import Literal

logger = logging.getLogger(__name__)

ThemeMode = Literal["light", "dark"]
SystemMode = Literal["system", "light", "dark"]

# Палитра sv-ttk-спайка. Accent — тот же зелёный, что у tray IDLE.
LIGHT = {
    "bg": "#F5F7FB",
    "sidebar": "#FFFFFF",
    "sidebar_text": "#172033",
    "sidebar_muted": "#334155",
    "sidebar_active": "#E8F5EF",
    "sidebar_active_text": "#1F6F4A",
    "sidebar_active_bar": "#2E7D5B",
    "sidebar_hover": "#F0F7F3",
    "card": "#FFFFFF",
    "card_alt": "#F8FAFC",
    "text": "#172033",
    "muted": "#475569",
    "disabled_text": "#64748B",
    "border": "#CBD5E1",
    "control_border": "#94A3B8",
    "button_fill": "#E2E8F0",
    "button_hover": "#D5DFEA",
    "button_pressed": "#C7D2DF",
    "button_disabled": "#F1F5F9",
    "accent": "#2E7D5B",
    "accent_hover": "#256A4D",
    "recording": "#C0392B",
    "processing": "#D4A017",
    "segment": "#EEF2F7",
    "segment_active": "#FFFFFF",
    "status_text": "#334155",
}

DARK = {
    "bg": "#0B1220",
    "sidebar": "#0E1626",
    "sidebar_text": "#E7EEFC",
    "sidebar_muted": "#B6C6DE",
    "sidebar_active": "#123328",
    "sidebar_active_text": "#7EE2B8",
    "sidebar_active_bar": "#34D399",
    "sidebar_hover": "#152238",
    "card": "#121C2E",
    "card_alt": "#17243A",
    "text": "#E7EEFC",
    "muted": "#91A3BF",
    "disabled_text": "#7C8BA5",
    "border": "#26364F",
    "control_border": "#4B5D78",
    "button_fill": "#1E2C42",
    "button_hover": "#26364F",
    "button_pressed": "#2F4159",
    "button_disabled": "#17243A",
    "accent": "#34D399",
    "accent_hover": "#2BBF8A",
    "recording": "#F87171",
    "processing": "#FBBF24",
    "segment": "#16233A",
    "segment_active": "#121C2E",
    "status_text": "#B6C6DE",
}

SPACING = {"xs": 4, "sm": 8, "md": 12, "lg": 16, "xl": 24, "xxl": 32}

# Именованные шрифты живут в Tk-интерпретаторе только пока есть Python-ссылка:
# без реестра `tkfont.Font` удаляется сборщиком мусора сразу после apply_theme.
_FONTS: dict[str, tkfont.Font] = {}
FONT_TOKENS = (
    ("LV.Body", 11, "normal"),
    ("LV.Small", 10, "normal"),
    ("LV.Subtitle", 12, "normal"),
    ("LV.CardTitle", 12, "bold"),
    ("LV.Section", 13, "bold"),
    ("LV.Title", 20, "bold"),
    ("LV.SidebarTitle", 14, "bold"),
)

# Разрешённые переходы стилей «родитель → ребёнок»: рамка/карточка и строки
# внутри карточки. Всё остальное считается находкой, даже если это ttk-стиль
# по умолчанию (белая плашка внутри карточки обязана быть видна).
AUDIT_STYLE_PAIRS = {
    ("TFrame", "LVCardBorder.TFrame"),
    ("LVCardBorder.TFrame", "LVCard.TFrame"),
    ("LVCard.TFrame", "LVCard.TFrame"),
}


@dataclass(frozen=True)
class Theme:
    mode: ThemeMode
    colors: dict[str, str]
    ui_font: str
    mono_font: str


def normalize_mode(mode: str | None) -> ThemeMode:
    """Привести пользовательский режим к light/dark; неизвестное — light."""
    return "dark" if str(mode or "").strip().lower() == "dark" else "light"


def system_theme_mode() -> ThemeMode:
    """Прочитать тему Windows; при ошибке — light (без падения UI)."""
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        return "light" if int(value) else "dark"
    except Exception as exc:  # noqa: BLE001 — тема не должна ронять окно
        logger.debug("system_theme_unavailable error=%s", type(exc).__name__)
        return "light"


def resolve_mode(mode: str | None) -> ThemeMode:
    """system → тема Windows; light/dark → как задано."""
    requested = str(mode or "system").strip().lower()
    if requested == "system":
        return system_theme_mode()
    return normalize_mode(requested)


def get_theme(mode: str | None = "light") -> Theme:
    resolved = normalize_mode(mode)
    colors = DARK if resolved == "dark" else LIGHT
    return Theme(
        mode=resolved,
        colors=colors,
        ui_font="Segoe UI Variable Text",
        mono_font="Cascadia Code",
    )


def set_dpi_awareness() -> str:
    """Per-Monitor V2 до создания Tk; fallback-и; вернуть имя успешного API."""
    try:
        user32 = ctypes.windll.user32
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return "per-monitor-v2"
    except Exception as exc:  # noqa: BLE001
        logger.debug("dpi_context_failed error=%s", type(exc).__name__)
    try:
        shcore = ctypes.windll.shcore
        if shcore.SetProcessDpiAwareness(2) == 0:
            return "per-monitor"
    except Exception as exc:  # noqa: BLE001
        logger.debug("dpi_shcore_failed error=%s", type(exc).__name__)
    try:
        if ctypes.windll.user32.SetProcessDPIAware():
            return "system"
    except Exception as exc:  # noqa: BLE001
        logger.debug("dpi_legacy_failed error=%s", type(exc).__name__)
    return "none"


def apply_theme(root, mode: str = "system") -> Theme:
    """Применить sv-ttk и стили GovoRun к уже созданному root."""
    import tkinter as tk
    from tkinter import font as tkfont, ttk

    resolved = resolve_mode(mode)
    import sv_ttk

    sv_ttk.set_theme(resolved)
    theme = get_theme(resolved)
    c = theme.colors
    style = ttk.Style(root)

    # Шрифты: Segoe UI Variable есть на Win11; Consolas — гарантированный fallback.
    families = set(tkfont.families(root))
    ui_family = next(
        (f for f in ("Segoe UI Variable Text", "Segoe UI", "Inter") if f in families),
        "TkDefaultFont",
    )
    mono_family = next(
        (f for f in ("Cascadia Code", "Consolas", "Courier New") if f in families),
        "TkFixedFont",
    )
    theme = Theme(resolved, c, ui_family, mono_family)
    for name, size, weight in FONT_TOKENS:
        font = _FONTS.get(name)
        if font is not None and font._tk is not root.tk:
            font = None  # шрифт от прежнего Tk-интерпретатора
        if font is None:
            _FONTS[name] = tkfont.Font(
                root=root, name=name, family=ui_family, size=size, weight=weight
            )
        else:
            font.configure(family=ui_family, size=size, weight=weight)

    root.configure(bg=c["bg"])
    style.configure(".", background=c["bg"], foreground=c["text"], font="LV.Body")
    style.configure("TFrame", background=c["bg"])
    style.configure("Sidebar.TFrame", background=c["sidebar"])
    # Card.TFrame из sv-ttk рисуется image-элементом: его background не меняет
    # заливку. Оставляем стиль для мастера, а настройки красим своими поверхностями.
    style.configure("Card.TFrame", background=c["card"], relief="flat", borderwidth=0)
    style.configure("CardAlt.TFrame", background=c["card_alt"], relief="flat", borderwidth=0)
    style.configure("LVCardBorder.TFrame", background=c["border"], padding=1)
    style.configure("LVCard.TFrame", background=c["card"], relief="flat", borderwidth=0)
    style.configure("TLabel", background=c["bg"], foreground=c["text"])
    style.configure("Muted.TLabel", background=c["bg"], foreground=c["muted"], font="LV.Small")
    style.configure("Card.TLabel", background=c["card"], foreground=c["text"])
    style.configure("CardValue.TLabel", background=c["card"], foreground=c["text"], font="LV.Body")
    style.configure("CardMuted.TLabel", background=c["card"], foreground=c["status_text"], font="LV.Small")
    style.configure("LVCardLabel.TLabel", background=c["card"], foreground=c["text"])
    style.configure("LVCardValue.TLabel", background=c["card"], foreground=c["text"], font="LV.Body")
    style.configure("LVCardMuted.TLabel", background=c["card"], foreground=c["status_text"], font="LV.Small")
    style.configure("LVCardTitle.TLabel", background=c["card"], foreground=c["text"], font="LV.CardTitle")
    style.configure(
        "Card.TEntry",
        fieldbackground=c["card"],
        foreground=c["text"],
        bordercolor=c["border"],
        lightcolor=c["border"],
        darkcolor=c["border"],
        insertcolor=c["text"],
        padding=(SPACING["sm"], 6),
    )
    style.configure(
        "Card.TCombobox",
        fieldbackground=c["card"],
        background=c["card"],
        foreground=c["text"],
        arrowcolor=c["muted"],
        bordercolor=c["border"],
        lightcolor=c["border"],
        darkcolor=c["border"],
        padding=(SPACING["sm"], 5),
    )
    style.map(
        "Card.TCombobox",
        fieldbackground=[("readonly", c["card"])],
        foreground=[("readonly", c["text"])],
        background=[("active", c["card_alt"])],
    )
    style.configure(
        "Card.TSpinbox",
        fieldbackground=c["card"],
        background=c["card"],
        foreground=c["text"],
        arrowcolor=c["muted"],
        bordercolor=c["border"],
        lightcolor=c["border"],
        darkcolor=c["border"],
        padding=(SPACING["sm"], 5),
    )
    style.configure("CardTitle.TLabel", background=c["card"], foreground=c["text"], font="LV.CardTitle")
    style.configure("Subtitle.TLabel", background=c["bg"], foreground=c["status_text"], font="LV.Subtitle")
    style.configure("Title.TLabel", background=c["bg"], foreground=c["text"], font="LV.Title")
    style.configure("SidebarTitle.TLabel", background=c["sidebar"], foreground=c["sidebar_text"], font="LV.SidebarTitle")
    style.configure("SidebarMuted.TLabel", background=c["sidebar"], foreground=c["sidebar_muted"], font="LV.Small")
    style.configure("Sidebar.TButton", background=c["sidebar"], foreground=c["sidebar_muted"], borderwidth=0, padding=(14, 9), anchor="w", font="LV.Body")
    style.map("Sidebar.TButton", background=[("active", c["sidebar_hover"])], foreground=[("active", c["sidebar_text"])])
    style.configure("SidebarActive.TButton", background=c["sidebar_active"], foreground=c["sidebar_active_text"], borderwidth=0, padding=(14, 9), anchor="w", font="LV.Body")
    style.configure("Accent.TButton", background=c["accent"], foreground="#FFFFFF", borderwidth=0, padding=(14, 8), font="LV.Body")
    style.map("Accent.TButton", background=[("active", c["accent_hover"]), ("disabled", c["border"])])
    style.configure("Secondary.TButton", padding=(14, 8), font="LV.Body")
    style.configure("Card.TCheckbutton", background=c["card"], foreground=c["text"])
    style.map("Card.TCheckbutton", background=[("active", c["card"])])
    style.configure("Card.TRadiobutton", background=c["card"], foreground=c["text"])
    style.map("Card.TRadiobutton", background=[("active", c["card"])])
    style.configure("TSeparator", background=c["border"])
    style.configure("Card.TSeparator", background=c["border"])
    style.configure("Status.TLabel", background=c["card_alt"], foreground=c["status_text"], padding=(8, 8), font="LV.Body")
    style.configure("Error.TLabel", background=c["card_alt"], foreground=c["recording"], padding=(8, 8), font="LV.Body")
    style.configure("Badge.TLabel", background=c["sidebar_active"], foreground=c["sidebar_active_text"], padding=(6, 2), font="LV.Small")
    style.configure("BadgeMuted.TLabel", background=c["card_alt"], foreground=c["muted"], padding=(8, 3), font="LV.Small")
    return theme


def audit(root, *, whitelist=None) -> list[dict]:
    """Сравнить эффективный фон виджетов с фоном их родителей.

    Чистая диагностика: не создаёт root, не импортирует tkinter на уровне
    модуля и не меняет внешний вид. Возвращает записи
    ``{"path", "widget", "actual", "expected"}`` для фонов, отличающихся от
    родительских. ``whitelist`` — имена классов tk/ttk, стилей ttk и/или
    сегментов пути (например, ``footer``, ``segment_buttons``), где контраст
    намерен (accent-кнопки, сегменты темы, футер, разделители). Переходы
    ``AUDIT_STYLE_PAIRS`` задают намеренные пары «стиль родителя → стиль
    ребёнка». ttk-виджет без явного ``style`` сравнивается по реальному
    фону своего класса, а не по фону родителя.
    """
    import tkinter as tk
    from tkinter import ttk

    style = ttk.Style(root)
    ignored = {str(name) for name in (whitelist or ())}
    findings: list[dict] = []

    def normalized(value: str | None) -> str | None:
        if not value:
            return None
        try:
            red, green, blue = root.winfo_rgb(str(value))
        except tk.TclError:
            return None
        return "#%02X%02X%02X" % (red // 257, green // 257, blue // 257)

    def identity(widget) -> tuple[str, bool]:
        """Вернуть (имя стиля/класса, объявлен ли стиль явно)."""
        cls = widget.winfo_class()
        if not isinstance(widget, ttk.Widget):
            return cls, False
        try:
            declared = str(widget.cget("style") or "")
        except tk.TclError:
            declared = ""
        return (declared or cls), bool(declared)

    def child_name(parent, child) -> str:
        for name, value in getattr(parent, "__dict__", {}).items():
            if name.startswith("_") or name == "children":
                continue
            if isinstance(value, tk.Misc) and str(value) == str(child):
                return name
            if isinstance(value, dict):
                for key, item in value.items():
                    if isinstance(item, tk.Misc) and str(item) == str(child):
                        return f"{name}[{key}]"
        return str(child).rsplit(".", 1)[-1]

    def style_background(name: str) -> str | None:
        # style.lookup сам проходит цепочку Card.TLabel -> TLabel -> '.',
        # но явный обход страхует стили без полной цепочки.
        parts = name.split(".")
        while parts:
            try:
                value = style.lookup(".".join(parts), "background")
            except tk.TclError:
                value = ""
            if value:
                return str(value)
            parts.pop()
        try:
            value = style.lookup(".", "background")
        except tk.TclError:
            value = ""
        return str(value) if value else None

    def effective(widget, inherited: str | None) -> str | None:
        if isinstance(widget, ttk.Widget):
            name, _declared = identity(widget)
            # Даже без явного style ttk-виджет рисует фон своего класса.
            # Молча наследовать фон родителя — значит не заметить плашку.
            return normalized(style_background(name)) or inherited
        for option in ("background", "bg"):
            try:
                value = widget.cget(option)
            except tk.TclError:
                continue
            if value:
                return normalized(str(value))
        return inherited

    def excused(widget, path: str) -> bool:
        name, _declared = identity(widget)
        if widget.winfo_class() in ignored or name in ignored:
            return True
        for segment in path.split("."):
            label = segment.split("[", 1)[1].rstrip("]") if "[" in segment else ""
            for candidate in (segment, label):
                if not candidate:
                    continue
                if candidate in ignored or any(
                    candidate.startswith(item + "[") for item in ignored
                ):
                    return True
        return False

    def walk(widget, parent_bg: str | None, path: str, parent_style: str | None) -> None:
        actual = effective(widget, parent_bg)
        name = identity(widget)[0]
        if parent_bg is not None and actual is not None and actual != parent_bg:
            pair = (parent_style, name)
            if pair not in AUDIT_STYLE_PAIRS and not excused(widget, path):
                findings.append(
                    {
                        "path": path,
                        "widget": name,
                        "actual": actual,
                        "expected": parent_bg,
                    }
                )
        for child in widget.winfo_children():
            child_label = child_name(widget, child)
            walk(child, actual, f"{path}.{child.winfo_class()}[{child_label}]", name)

    walk(root, None, "root", None)
    return findings
