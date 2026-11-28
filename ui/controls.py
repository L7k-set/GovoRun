"""Небольшой набор контролов для единого современного вида GovoRun.

Tk/ttk не умеет рисовать WinUI-поля, поэтому здесь нет нативных «рамок 2019»:
- Field — плоское поле с мягкой рамкой и accent-focus;
- Select — кастомный popup вместо ttk.Combobox;
- Segmented — выбор одного из двух режимов;

Все контролы используют палитру темы и не зависят от системного ttk-темы.
"""
from __future__ import annotations

import math
import tkinter as tk
from tkinter import ttk
from typing import Any, Callable, Iterable

from ui.strings import t

SELECT_MAX_VISIBLE_ROWS = 8
SELECT_SCREEN_MARGIN = 8
SELECT_ROW_PADY = 6

_OPEN_SELECT: "Select | None" = None


def _palette(colors: dict[str, str]) -> dict[str, str]:
    return {
        "bg": colors.get("bg", "#F5F7FB"),
        "card": colors.get("card", "#FFFFFF"),
        "card_alt": colors.get("card_alt", "#F2F4F7"),
        "field": colors.get("field", colors.get("card", "#FFFFFF")),
        "popup": colors.get("popup", colors.get("card", "#FFFFFF")),
        "hover": colors.get("hover", colors.get("card_alt", "#F2F4F7")),
        "segment_active": colors.get("segment_active", colors.get("card", "#FFFFFF")),
        "text": colors.get("text", "#172033"),
        "muted": colors.get("muted", "#64748B"),
        "border": colors.get("border", "#D8E0EA"),
        "control_border": colors.get("control_border", colors.get("border", "#D8E0EA")),
        "disabled": colors.get("disabled_text", colors.get("border", "#D8E0EA")),
        "accent": colors.get("accent", "#2E7D5B"),
        "accent_hover": colors.get("accent_hover", "#198754"),
    }


class Field(tk.Frame):
    """Однострочное поле без нативной 3D-рамки."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        colors: dict[str, str],
        font: tuple[str, int],
        textvariable: tk.Variable | None = None,
        width: int = 24,
        state: str = "normal",
    ) -> None:
        c = _palette(colors)
        super().__init__(
            parent,
            bg=c["card"],
            highlightthickness=1,
            highlightbackground=c["control_border"],
            highlightcolor=c["accent"],
            bd=0,
        )
        self.colors = c
        self._focused = False
        self.entry = tk.Entry(
            self,
            textvariable=textvariable,
            width=width,
            bd=0,
            relief="flat",
            highlightthickness=0,
            bg=c["card"],
            fg=c["text"],
            insertbackground=c["text"],
            readonlybackground=c["card"],
            disabledbackground=c["card"],
            disabledforeground=c["disabled"],
            font=font,
            state=state,
        )
        self.entry.pack(fill="x", expand=True, padx=10, pady=7)
        self.entry.bind("<FocusIn>", lambda _e: self._focus(True))
        self.entry.bind("<FocusOut>", lambda _e: self._focus(False))
        # tk.Entry с цветом SystemWindow при первой реализации сбрасывает
        # -background на системный; возвращаем цвет после geometry.
        try:
            self.after_idle(self._paint_entry)
        except tk.TclError:
            pass

    def _focus(self, active: bool) -> None:
        self._focused = bool(active)
        self._paint_frame()

    def _paint_frame(self) -> None:
        self.configure(
            highlightbackground=self.colors["accent"]
            if self._focused
            else self.colors["control_border"]
        )

    def _paint_entry(self) -> None:
        c = self.colors
        try:
            self.entry.configure(
                bg=c["card"],
                fg=c["text"],
                insertbackground=c["text"],
                readonlybackground=c["card"],
                disabledbackground=c["card"],
                disabledforeground=c["disabled"],
            )
        except tk.TclError:
            pass

    def apply_colors(self, colors: dict[str, str]) -> None:
        c = _palette(colors)
        self.colors = c
        self.configure(bg=c["card"], highlightcolor=c["accent"])
        self._paint_entry()
        self._paint_frame()

    def get(self) -> str:
        return self.entry.get()

    def set(self, value: Any) -> None:
        # Программная установка должна работать и в readonly/disabled.
        current = str(self.entry.cget("state"))
        if current != "normal":
            self.entry.configure(state="normal")
        try:
            self.entry.delete(0, "end")
            self.entry.insert(0, "" if value is None else str(value))
        finally:
            if current != "normal":
                self.entry.configure(state=current)

    def configure_state(self, state: str) -> None:
        self.entry.configure(state=state)


class Select(tk.Frame):
    """Кастомный select: поле + popup из строк, без ttk.Combobox.

    Popup показывает не больше ``MAX_VISIBLE_ROWS`` строк; остальное
    прокручивается колесом или полосой. Фокус на время popup уходит в него,
    клавиши ↑/↓/Home/End/Enter/Esc работают без мыши. Клик вне popup
    закрывает его и в приложении, и через FocusOut при переходе в другое окно.
    """

    MAX_VISIBLE_ROWS = SELECT_MAX_VISIBLE_ROWS

    def __init__(
        self,
        parent: tk.Misc,
        *,
        colors: dict[str, str],
        font: tuple[str, int],
        values: Iterable[str],
        variable: tk.StringVar,
        on_change: Callable[[str], None] | None = None,
        width: int = 36,
        display: Callable[[str], str] | None = None,
    ) -> None:
        c = _palette(colors)
        super().__init__(
            parent,
            bg=c["field"],
            highlightthickness=1,
            highlightbackground=c["control_border"],
            bd=0,
        )
        self.colors = c
        self.font = font
        self.variable = variable
        self.values = list(values)
        self.on_change = on_change
        self.width = width
        self._display = display or (lambda value: str(value))
        self._display_var = tk.StringVar(value=self._display(str(variable.get())))
        self._display_trace = variable.trace_add("write", self._on_value_change)
        self._popup: tk.Toplevel | None = None
        self._rows: list[tk.Label] = []
        self._popup_shell: tk.Frame | None = None
        self._popup_canvas: tk.Canvas | None = None
        self._popup_scrollbar: ttk.Scrollbar | None = None
        self._active_index = -1
        self._row_height = 0
        self._click_binding: str | None = None
        self._popup_had_focus = False
        self._initial_scroll_done = False

        self._text = tk.Label(
            self,
            textvariable=self._display_var,
            bg=c["field"],
            fg=c["text"],
            font=font,
            anchor="w",
            padx=10,
            pady=7,
            width=width,
        )
        self._text.pack(side="left", fill="x", expand=True)
        self._arrow = tk.Label(
            self,
            text="⌄",
            bg=c["field"],
            fg=c["muted"],
            font=(font[0], font[1] + 2),
            padx=10,
            cursor="hand2",
        )
        self._arrow.pack(side="right")
        for widget in (self, self._text, self._arrow):
            widget.bind("<Button-1>", lambda _e: self.open())
            widget.configure(cursor="hand2")
        self.bind("<Destroy>", self._on_destroy, add="+")

    # ------------------------------------------------------------------ public

    def set_values(self, values: Iterable[str]) -> None:
        self.values = list(values)
        self._display_var.set(self._display(str(self.variable.get())))
        if self._popup is not None:
            self.close()

    def _on_value_change(self, *_args: Any) -> None:
        try:
            self._display_var.set(self._display(str(self.variable.get())))
        except tk.TclError:
            pass

    def apply_colors(self, colors: dict[str, str]) -> None:
        """Переключить палитру поля, стрелки, popup и подсветки строк."""
        if self._popup is not None:
            self.close()
        c = _palette(colors)
        self.colors = c
        try:
            self.configure(bg=c["field"], highlightbackground=c["control_border"])
            self._text.configure(bg=c["field"], fg=c["text"])
            self._arrow.configure(bg=c["field"], fg=c["muted"])
        except tk.TclError:
            pass

    # ------------------------------------------------------------------- popup

    def open(self) -> None:
        if self._popup is not None:
            self.close()
            return
        if not self.values:
            return
        self._close_other_popup()
        self.update_idletasks()
        c = self.colors
        popup = tk.Toplevel(self)
        popup.withdraw()
        popup.overrideredirect(True)
        popup.attributes("-topmost", True)
        popup.configure(bg=c["control_border"])
        self._popup = popup
        global _OPEN_SELECT
        _OPEN_SELECT = self
        self._popup_had_focus = False

        shell = tk.Frame(popup, bg=c["popup"], bd=0)
        shell.pack(fill="both", expand=True, padx=1, pady=1)
        self._popup_shell = shell

        canvas = tk.Canvas(shell, bg=c["popup"], bd=0, highlightthickness=0)
        list_frame = tk.Frame(canvas, bg=c["popup"], bd=0)
        self._popup_canvas = canvas
        self._rows = []
        for value in self.values:
            row = tk.Label(
                list_frame,
                text=self._display(value),
                bg=c["popup"],
                fg=c["text"],
                font=self.font,
                anchor="w",
                padx=10,
                pady=SELECT_ROW_PADY,
                cursor="hand2",
            )
            row.pack(fill="x")
            index = len(self._rows)
            row.bind("<Enter>", lambda _e, i=index: self._set_active(i))
            row.bind("<Button-1>", lambda _e, v=value: self._choose(v))
            row.bind("<MouseWheel>", self._on_wheel)
            self._rows.append(row)

        list_frame.update_idletasks()
        total_height = list_frame.winfo_reqheight()
        self._row_height = max(1, total_height // max(1, len(self.values)))
        visible_rows = min(len(self.values), self.MAX_VISIBLE_ROWS)
        content_height = self._row_height * len(self.values)

        if len(self.values) > visible_rows:
            scrollbar = ttk.Scrollbar(shell, orient="vertical", command=canvas.yview)
            scrollbar.pack(side="right", fill="y")
            canvas.configure(yscrollcommand=scrollbar.set)
            self._popup_scrollbar = scrollbar

        canvas.pack(side="left", fill="both", expand=True)
        window_id = canvas.create_window((0, 0), window=list_frame, anchor="nw")
        self._initial_scroll_done = False
        canvas.bind(
            "<Configure>",
            lambda event: canvas.itemconfigure(window_id, width=max(1, event.width)),
        )
        canvas.bind("<Configure>", self._on_popup_canvas_configure, add="+")
        canvas.bind("<MouseWheel>", self._on_wheel)

        # Клик вне popup внутри приложения закрывает его даже там, где
        # overrideredirect не отдаёт FocusOut.
        toplevel = self.winfo_toplevel()
        self._click_binding = toplevel.bind("<Button-1>", self._on_toplevel_click, add="+")

        self.update_idletasks()
        x = self.winfo_rootx()
        y = self.winfo_rooty() + self.winfo_height() + 2
        width = max(self.winfo_width(), 180)
        height = self._row_height * visible_rows + 2
        screen_width = popup.winfo_screenwidth()
        screen_height = popup.winfo_screenheight()
        x = max(
            SELECT_SCREEN_MARGIN,
            min(x, screen_width - width - SELECT_SCREEN_MARGIN),
        )
        max_height = max(
            self._row_height + 2, screen_height - 2 * SELECT_SCREEN_MARGIN
        )
        height = min(height, max_height)
        if y + height > screen_height - SELECT_SCREEN_MARGIN:
            above = self.winfo_rooty() - height - 2
            if above >= SELECT_SCREEN_MARGIN:
                y = above
            else:
                y = max(
                    SELECT_SCREEN_MARGIN,
                    screen_height - height - SELECT_SCREEN_MARGIN,
                )
        popup.geometry(f"{width}x{height}+{x}+{y}")
        popup.deiconify()
        popup.update_idletasks()
        canvas.configure(scrollregion=(0, 0, width, content_height))
        current = str(self.variable.get())
        self._active_index = self.values.index(current) if current in self.values else 0
        self._paint_rows()
        canvas.yview_moveto(0)

        popup.bind("<Escape>", lambda _e: self.close())
        popup.bind("<Up>", lambda _e: self._move(-1))
        popup.bind("<Down>", lambda _e: self._move(1))
        popup.bind("<Home>", lambda _e: self._jump(0))
        popup.bind("<End>", lambda _e: self._jump(len(self.values) - 1))
        popup.bind("<Return>", lambda _e: self._accept())
        popup.bind("<KP_Enter>", lambda _e: self._accept())
        popup.bind("<FocusIn>", lambda _e: self._mark_popup_focus())
        popup.bind("<FocusOut>", self._on_focus_out)
        popup.bind("<MouseWheel>", self._on_wheel)
        try:
            popup.focus_force()
        except tk.TclError:
            pass
        self.configure(highlightbackground=c["accent"])

    def _on_popup_canvas_configure(self, event: tk.Event) -> None:
        """Первый реальный размер canvas: показать текущий пункт, а не верх."""
        canvas = self._popup_canvas
        if canvas is None or self._initial_scroll_done:
            return
        if int(getattr(event, "height", 0) or 0) <= 1:
            return
        self._initial_scroll_done = True
        canvas.yview_moveto(0)
        self._ensure_visible(self._active_index)

    def close(self, *, restore_focus: bool = False) -> None:
        global _OPEN_SELECT
        try:
            self.configure(highlightbackground=self.colors["control_border"])
        except tk.TclError:
            pass
        self._unbind_toplevel_click()
        popup = self._popup
        self._popup = None
        if _OPEN_SELECT is self:
            _OPEN_SELECT = None
        self._popup_shell = None
        self._popup_canvas = None
        self._popup_scrollbar = None
        self._popup_had_focus = False
        self._initial_scroll_done = False
        self._active_index = -1
        self._row_height = 0
        self._rows.clear()
        if popup is not None:
            try:
                popup.destroy()
            except tk.TclError:
                pass
        if restore_focus:
            try:
                self._text.focus_set()
            except tk.TclError:
                pass

    def _choose(self, value: str) -> None:
        self.variable.set(value)
        try:
            if self.on_change is not None:
                self.on_change(value)
        finally:
            self.close(restore_focus=True)

    # ---------------------------------------------------------------- keyboard

    def _paint_rows(self) -> None:
        active_bg = self.colors["hover"]
        normal_bg = self.colors["popup"]
        for index, row in enumerate(self._rows):
            row.configure(bg=active_bg if index == self._active_index else normal_bg)

    def _set_active(self, index: int) -> None:
        if not self._rows:
            return
        self._active_index = max(0, min(len(self._rows) - 1, int(index)))
        self._paint_rows()

    def _move(self, delta: int) -> str:
        if not self._rows:
            return "break"
        if self._active_index < 0:
            index = 0 if delta >= 0 else len(self._rows) - 1
        else:
            index = self._active_index + delta
        self._set_active(index)
        self._ensure_visible(self._active_index)
        return "break"

    def _jump(self, index: int) -> str:
        self._set_active(index)
        self._ensure_visible(self._active_index)
        return "break"

    def _accept(self) -> str:
        if 0 <= self._active_index < len(self.values):
            self._choose(self.values[self._active_index])
        else:
            self.close(restore_focus=True)
        return "break"

    def _ensure_visible(self, index: int) -> None:
        canvas = self._popup_canvas
        if canvas is None or index < 0 or self._row_height <= 0:
            return
        total = float(self._row_height * len(self.values))
        if total <= 0:
            return
        first, last = canvas.yview()
        top = first * total
        view_height = max(0.0, (last - first) * total)
        if view_height <= 1.0:
            return
        row_top = index * self._row_height
        row_bottom = row_top + self._row_height
        if row_top < top:
            canvas.yview_moveto(row_top / total)
        elif row_bottom > top + view_height:
            canvas.yview_moveto(max(0.0, (row_bottom - view_height) / total))

    # ---------------------------------------------------------------- closing

    def _on_wheel(self, event: tk.Event) -> str:
        delta = int(getattr(event, "delta", 0) or 0)
        if delta == 0:
            return "break"
        self._scroll_rows(-3 if delta > 0 else 3)
        return "break"

    def _scroll_rows(self, rows: int) -> None:
        canvas = self._popup_canvas
        if canvas is None or self._row_height <= 0:
            return
        total = float(self._row_height * len(self.values))
        first, last = canvas.yview()
        view_height = max(0.0, (last - first) * total)
        if total <= view_height:
            return
        position = first * total + rows * self._row_height
        position = max(0.0, min(position, total - view_height))
        canvas.yview_moveto(position / total)

    def _mark_popup_focus(self) -> None:
        self._popup_had_focus = True

    def _on_focus_out(self, _event: tk.Event) -> None:
        if self._popup is not None:
            self.after_idle(self._check_popup_focus)

    def _check_popup_focus(self) -> None:
        popup = self._popup
        if popup is None or not self._popup_had_focus:
            return
        try:
            focus = popup.focus_get()
        except (KeyError, tk.TclError):
            focus = None
        if focus is None or not self._is_inside(focus, popup):
            self.close()

    def _on_toplevel_click(self, event: tk.Event) -> None:
        if self._popup is None:
            return
        widget = getattr(event, "widget", None)
        if widget is not None and self._is_inside(widget, self):
            return
        self.close()

    def _unbind_toplevel_click(self) -> None:
        if self._click_binding is None:
            return
        try:
            self.winfo_toplevel().unbind("<Button-1>", self._click_binding)
        except tk.TclError:
            pass
        self._click_binding = None

    def _close_other_popup(self) -> None:
        other = _OPEN_SELECT
        if other is not None and other is not self:
            other.close()

    @staticmethod
    def _is_inside(widget: tk.Misc, ancestor: tk.Misc) -> bool:
        node: tk.Misc | None = widget
        while node is not None:
            if node is ancestor:
                return True
            node = getattr(node, "master", None)
        return False

    def _on_destroy(self, event: tk.Event) -> None:
        if getattr(event, "widget", None) is not self:
            return
        global _OPEN_SELECT
        if _OPEN_SELECT is self:
            _OPEN_SELECT = None
        try:
            self.variable.trace_remove("write", self._display_trace)
        except tk.TclError:
            pass
        self._popup = None
        self._rows.clear()


class NumberField(tk.Frame):
    """Целое число с кнопками «−/+» вместо ttk.Spinbox.

    Значение всегда остаётся в ``[minimum, maximum]``; пустое или
    некорректное содержимое при Enter/FocusOut возвращается к последнему
    валидному. Колесо и ↑/↓ меняют на ``step``, PageUp/PageDown — на десять
    шагов. В readonly/disabled кнопки и клавиши не меняют значение.
    """

    PAGE_STEPS = 10

    def __init__(
        self,
        parent: tk.Misc,
        *,
        colors: dict[str, str],
        font: tuple[str, int],
        textvariable: tk.StringVar,
        minimum: int,
        maximum: int,
        step: int = 1,
        width: int = 110,
        state: str = "normal",
        on_change: Callable[[int], None] | None = None,
    ) -> None:
        c = _palette(colors)
        low, high = int(minimum), int(maximum)
        if high < low:
            low, high = high, low
        super().__init__(
            parent,
            bg=c["field"],
            highlightthickness=1,
            highlightbackground=c["control_border"],
            highlightcolor=c["accent"],
            bd=0,
            width=width,
        )
        self.colors = c
        self.font = font
        self.variable = textvariable
        self.minimum = low
        self.maximum = high
        self.step = max(1, int(step))
        self.width = width
        self.on_change = on_change
        self._state = "normal"
        self._focused = False
        self._hover: str | None = None
        self._pressed: str | None = None
        self._last_valid = low

        chars = max(3, len(str(self.maximum)) + 1)
        self._entry = tk.Entry(
            self,
            textvariable=textvariable,
            width=chars,
            bd=0,
            relief="flat",
            highlightthickness=0,
            bg=c["field"],
            fg=c["text"],
            insertbackground=c["text"],
            readonlybackground=c["field"],
            disabledbackground=c["field"],
            disabledforeground=c["disabled"],
            justify="center",
            font=font,
        )
        self._minus = self._make_button("−")
        self._plus = self._make_button("+")
        entry_pady = 7
        self._minus.grid(row=0, column=0, sticky="ns")
        self._entry.grid(row=0, column=1, sticky="nsew", padx=2, pady=entry_pady)
        self._plus.grid(row=0, column=2, sticky="ns")
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self.grid_propagate(False)
        self.configure(
            width=width, height=self._entry.winfo_reqheight() + 2 * entry_pady + 2
        )
        self._bind_events()
        self._sync_last_valid()
        textvariable.trace_add("write", self._on_variable_write)
        self.configure_state(state)
        # tk.Entry с цветом SystemWindow при первой реализации сбрасывает
        # -background на системный; возвращаем цвет после geometry.
        try:
            self.after_idle(self._paint_entry)
        except tk.TclError:
            pass

    # ------------------------------------------------------------------ public

    @property
    def state(self) -> str:
        return self._state

    def get(self) -> int:
        value = self._parse(self.variable.get())
        return self._clamp(self._last_valid if value is None else value)

    def set(self, value: Any) -> None:
        parsed = self._parse(value)
        self._apply(self._last_valid if parsed is None else parsed, notify=False)

    def configure_state(self, state: str) -> None:
        normalized = str(state or "normal").strip().lower()
        if normalized not in {"normal", "disabled", "readonly"}:
            normalized = "normal"
        self._state = normalized
        self._entry.configure(state=normalized)
        self._hover = None
        self._pressed = None
        if normalized == "disabled":
            self._focused = False
        self._paint_buttons()
        self._paint_frame()

    def apply_colors(self, colors: dict[str, str]) -> None:
        c = _palette(colors)
        self.colors = c
        self.configure(bg=c["field"])
        self._paint_entry()
        self._paint_buttons()
        self._paint_frame()

    def _paint_entry(self) -> None:
        c = self.colors
        try:
            self._entry.configure(
                bg=c["field"],
                fg=c["text"],
                insertbackground=c["text"],
                readonlybackground=c["field"],
                disabledbackground=c["field"],
                disabledforeground=c["disabled"],
            )
        except tk.TclError:
            pass

    # ---------------------------------------------------------------- internals

    def _make_button(self, text: str) -> tk.Label:
        return tk.Label(
            self,
            text=text,
            bg=self.colors["field"],
            fg=self.colors["muted"],
            font=(self.font[0], self.font[1] + 1),
            padx=6,
            cursor="hand2",
            takefocus=0,
        )

    def _bind_events(self) -> None:
        self.bind("<Button-1>", lambda _event: self._entry.focus_set())
        for widget in (self, self._entry, self._minus, self._plus):
            widget.bind("<MouseWheel>", self._on_wheel)
        self._entry.bind("<Up>", lambda _event: self._on_step(1))
        self._entry.bind("<Down>", lambda _event: self._on_step(-1))
        self._entry.bind("<Prior>", lambda _event: self._on_step(self.PAGE_STEPS))
        self._entry.bind("<Next>", lambda _event: self._on_step(-self.PAGE_STEPS))
        self._entry.bind("<Return>", lambda _event: self._commit())
        self._entry.bind("<KP_Enter>", lambda _event: self._commit())
        self._entry.bind("<FocusIn>", lambda _event: self._set_focus(True))
        self._entry.bind("<FocusOut>", lambda _event: self._set_focus(False))
        for name, button in (("minus", self._minus), ("plus", self._plus)):
            button.bind("<Enter>", lambda _event, n=name: self._set_hover(n, True))
            button.bind("<Leave>", lambda _event, n=name: self._set_hover(n, False))
            button.bind("<ButtonPress-1>", lambda _event, n=name: self._press(n))
            button.bind("<ButtonRelease-1>", lambda _event, n=name: self._release(n))

    def _parse(self, value: Any) -> int | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        try:
            return int(text)
        except (TypeError, ValueError):
            return None

    def _clamp(self, value: int) -> int:
        return max(self.minimum, min(self.maximum, int(value)))

    def _sync_last_valid(self) -> None:
        value = self._parse(self.variable.get())
        self._last_valid = self._clamp(self.minimum if value is None else value)

    def _on_variable_write(self, *_args: Any) -> None:
        value = self._parse(self.variable.get())
        if value is not None:
            self._last_valid = self._clamp(value)

    def _apply(self, value: int, *, notify: bool = True) -> int:
        value = self._clamp(value)
        self._last_valid = value
        text = str(value)
        if str(self.variable.get()) != text:
            self.variable.set(text)
        if notify and self.on_change is not None:
            self.on_change(value)
        return value

    def _nudge(self, steps: int) -> None:
        if self._state != "normal":
            return
        current = self._parse(self.variable.get())
        base = self._clamp(self._last_valid if current is None else current)
        self._apply(base + int(steps) * self.step)

    def _commit(self) -> str:
        if self._state != "normal":
            self._sync_last_valid()
            return "break"
        text = str(self.variable.get()).strip()
        value = self._parse(text)
        value = self._clamp(self._last_valid if value is None else value)
        changed = text != str(value)
        self._apply(value, notify=changed)
        return "break"

    def _on_step(self, steps: int) -> str:
        self._nudge(steps)
        return "break"

    def _on_wheel(self, event: tk.Event) -> str:
        delta = int(getattr(event, "delta", 0) or 0)
        if delta != 0 and self._state == "normal":
            self._nudge(1 if delta > 0 else -1)
        return "break"

    def _set_focus(self, focused: bool) -> None:
        self._focused = bool(focused)
        self._paint_frame()
        if not focused:
            self._commit()

    def _set_hover(self, name: str, inside: bool) -> None:
        if self._state != "normal":
            return
        if inside:
            self._hover = name
        elif self._hover == name:
            self._hover = None
        self._paint_buttons()

    def _press(self, name: str) -> str:
        if self._state != "normal":
            return "break"
        self._pressed = name
        self._paint_buttons()
        return "break"

    def _release(self, name: str) -> str:
        if self._pressed != name:
            return "break"
        self._pressed = None
        self._paint_buttons()
        if self._state == "normal":
            self._nudge(1 if name == "plus" else -1)
        return "break"

    def _paint_frame(self) -> None:
        active = self._focused and self._state != "disabled"
        self.configure(
            highlightbackground=self.colors["accent"] if active else self.colors["control_border"]
        )

    def _paint_buttons(self) -> None:
        c = self.colors
        for name, button in (("minus", self._minus), ("plus", self._plus)):
            if self._state != "normal":
                bg, fg = c["field"], c["disabled"]
            elif self._pressed == name:
                bg, fg = c["card_alt"], c["accent"]
            elif self._hover == name:
                bg, fg = c["card_alt"], c["text"]
            else:
                bg, fg = c["field"], c["muted"]
            button.configure(
                bg=bg,
                fg=fg,
                activebackground=c["card_alt"],
                activeforeground=c["accent"],
                disabledforeground=c["disabled"],
                cursor="hand2" if self._state == "normal" else "arrow",
            )


class Switch(tk.Frame):
    """Переключатель без ttk-индикатора: дорожка, кружок и подпись.

    Клик по любой части контрола или Space/Enter меняет BooleanVar. Рамка
    вокруг контрола служит focus-кольцом; disabled/readonly не переключаются.
    """

    TRACK_WIDTH = 42
    TRACK_HEIGHT = 24
    KNOB_RADIUS = 9
    KNOB_INSET = 2

    def __init__(
        self,
        parent: tk.Misc,
        *,
        colors: dict[str, str],
        font: tuple[str, int],
        text: str,
        variable: tk.BooleanVar,
        on_change: Callable[[bool], None] | None = None,
        state: str = "normal",
    ) -> None:
        c = _palette(colors)
        super().__init__(
            parent,
            bg=c["card"],
            highlightthickness=2,
            highlightbackground=c["card"],
            highlightcolor=c["accent"],
            bd=0,
            takefocus=1,
            cursor="hand2",
        )
        self.colors = c
        self.font = font
        self.text = text
        self.variable = variable
        self.on_change = on_change
        self._state = "normal"
        self._focused = False

        self._track = tk.Canvas(
            self,
            width=self.TRACK_WIDTH,
            height=self.TRACK_HEIGHT,
            bg=c["card"],
            bd=0,
            highlightthickness=0,
            cursor="hand2",
        )
        self._track.pack(side="left", padx=(0, 8))
        self._label = tk.Label(
            self,
            text=text,
            bg=c["card"],
            fg=c["text"],
            font=font,
            anchor="w",
            justify="left",
            cursor="hand2",
        )
        self._label.pack(side="left")
        for widget in (self, self._track, self._label):
            widget.bind("<Button-1>", self._on_click)
        self.bind("<space>", self._on_key)
        self.bind("<Return>", self._on_key)
        self.bind("<KP_Enter>", self._on_key)
        self.bind("<FocusIn>", lambda _event: self._set_focus(True))
        self.bind("<FocusOut>", lambda _event: self._set_focus(False))
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._trace = variable.trace_add("write", lambda *_args: self.repaint())
        self.configure_state(state)

    # ------------------------------------------------------------------ public

    @property
    def state(self) -> str:
        return self._state

    def get(self) -> bool:
        return bool(self.variable.get())

    def set(self, value: Any) -> None:
        self.variable.set(bool(value))

    def configure_state(self, state: str) -> None:
        normalized = str(state or "normal").strip().lower()
        if normalized not in {"normal", "disabled", "readonly"}:
            normalized = "normal"
        self._state = normalized
        cursor = "hand2" if normalized == "normal" else "arrow"
        self.configure(cursor=cursor, takefocus=1 if normalized == "normal" else 0)
        self._track.configure(cursor=cursor)
        self._label.configure(cursor=cursor)
        self._paint_focus()
        self.repaint()

    def apply_colors(self, colors: dict[str, str]) -> None:
        c = _palette(colors)
        self.colors = c
        self.configure(bg=c["card"], highlightcolor=c["accent"])
        self._track.configure(bg=c["card"])
        self._label.configure(bg=c["card"])
        self._paint_focus()
        self.repaint()

    # ---------------------------------------------------------------- internals

    def _on_click(self, _event: tk.Event) -> str:
        if self._state != "normal":
            return "break"
        try:
            self.focus_set()
        except tk.TclError:
            pass
        self._toggle()
        return "break"

    def _on_key(self, _event: tk.Event) -> str:
        if self._state == "normal":
            self._toggle()
        return "break"

    def _toggle(self) -> None:
        if self._state != "normal":
            return
        value = not bool(self.variable.get())
        self.variable.set(value)
        self.repaint()
        if self.on_change is not None:
            self.on_change(value)

    def _set_focus(self, active: bool) -> None:
        self._focused = bool(active)
        self._paint_focus()

    def _paint_focus(self) -> None:
        active = self._focused and self._state != "disabled"
        self.configure(
            highlightbackground=self.colors["accent"] if active else self.colors["card"]
        )

    def repaint(self) -> None:
        c = self.colors
        on = bool(self.variable.get())
        if self._state != "normal":
            track, border, knob, label_fg = (
                c["card_alt"],
                c["control_border"],
                c["card"],
                c["disabled"],
            )
        elif on:
            track, border, knob, label_fg = (
                c["accent"],
                c["accent"],
                "#FFFFFF",
                c["text"],
            )
        else:
            track, border, knob, label_fg = (
                c["card_alt"],
                c["control_border"],
                c["card"],
                c["text"],
            )
        self._label.configure(bg=c["card"], fg=label_fg)
        self._track.configure(bg=c["card"])
        self._draw_track(track, border, knob, on)

    def _draw_track(self, track: str, border: str, knob: str, on: bool) -> None:
        canvas = self._track
        canvas.delete("all")
        width, height = self.TRACK_WIDTH, self.TRACK_HEIGHT
        self._pill(0, 0, width, height, border)
        self._pill(1, 1, width - 1, height - 1, track)
        radius = self.KNOB_RADIUS
        center_y = height / 2
        if on:
            center_x = width - radius - self.KNOB_INSET
        else:
            center_x = radius + self.KNOB_INSET
        canvas.create_oval(
            center_x - radius,
            center_y - radius,
            center_x + radius,
            center_y + radius,
            fill=knob,
            outline=border,
            width=1,
        )

    def _pill(self, x0: float, y0: float, x1: float, y1: float, color: str) -> None:
        radius = (y1 - y0) / 2
        self._track.create_oval(x0, y0, x0 + 2 * radius, y1, fill=color, outline=color)
        self._track.create_oval(x1 - 2 * radius, y0, x1, y1, fill=color, outline=color)
        self._track.create_rectangle(
            x0 + radius, y0, x1 - radius, y1, fill=color, outline=color
        )

    def _on_destroy(self, event: tk.Event) -> None:
        if getattr(event, "widget", None) is not self:
            return
        try:
            self.variable.trace_remove("write", self._trace)
        except tk.TclError:
            pass


class Segmented(tk.Frame):
    """Два-три взаимоисключающих варианта в одном поле.

    ``variant="accent"`` (default) — поведение мастера: выбранный сегмент
    зелёный с белым текстом. ``variant="surface"`` — настройки: выбранный
    сегмент ``segment_active`` с accent-рамкой, без зелёной заливки.
    """

    VARIANTS = ("accent", "surface")

    def __init__(
        self,
        parent: tk.Misc,
        *,
        colors: dict[str, str],
        font: tuple[str, int],
        options: Iterable[tuple[str, str]],
        variable: tk.StringVar,
        on_change: Callable[[str], None] | None = None,
        variant: str = "accent",
    ) -> None:
        c = _palette(colors)
        self.variant = variant if variant in self.VARIANTS else "accent"
        background = c["card_alt"] if self.variant == "accent" else c["card"]
        super().__init__(parent, bg=background, bd=0)
        self.colors = c
        self.font = font
        self.variable = variable
        self.on_change = on_change
        self.options = list(options)
        self.buttons: dict[str, tk.Label] = {}
        self._focused_value: str | None = None
        self._hover_value: str | None = None
        self._create_buttons()
        variable.trace_add("write", lambda *_a: self.repaint())
        self.repaint()

    def _create_buttons(self) -> None:
        c = self.colors
        for value, label in self.options:
            item = tk.Label(
                self,
                text=label,
                bg=c["card"],
                fg=c["text"],
                font=self.font,
                padx=12,
                pady=7,
                cursor="hand2",
                anchor="center",
                bd=0,
                relief="flat",
                highlightthickness=1,
                highlightcolor=c["accent"],
                takefocus=1,
            )
            item.pack(side="left", fill="x", expand=True, padx=1, pady=1)
            item.bind("<Button-1>", lambda _e, v=value, w=item: self._on_click(v, w))
            item.bind("<Enter>", lambda _e, v=value: self._set_hover(v, True))
            item.bind("<Leave>", lambda _e, v=value: self._set_hover(v, False))
            item.bind("<FocusIn>", lambda _e, v=value: self._set_focus(v, True))
            item.bind("<FocusOut>", lambda _e, v=value: self._set_focus(v, False))
            item.bind("<Return>", lambda _e, v=value: self._choose(v))
            item.bind("<space>", lambda _e, v=value: self._choose(v))
            item.bind("<KP_Enter>", lambda _e, v=value: self._choose(v))
            item.bind("<Left>", lambda _e, v=value: self._move(v, -1))
            item.bind("<Right>", lambda _e, v=value: self._move(v, 1))
            self.buttons[value] = item

    def _on_click(self, value: str, item: tk.Label) -> str:
        try:
            item.focus_set()
        except tk.TclError:
            pass
        self._choose(value)
        return "break"

    def _choose(self, value: str) -> str:
        self.variable.set(value)
        self.repaint()
        if self.on_change is not None:
            self.on_change(value)
        return "break"

    def _move(self, value: str, delta: int) -> str:
        values = [item for item, _label in self.options]
        if value not in values:
            return "break"
        index = max(0, min(len(values) - 1, values.index(value) + delta))
        target = values[index]
        self._choose(target)
        item = self.buttons.get(target)
        if item is not None:
            try:
                item.focus_set()
            except tk.TclError:
                pass
        return "break"

    def _set_hover(self, value: str, inside: bool) -> None:
        if inside:
            self._hover_value = value
        elif self._hover_value == value:
            self._hover_value = None
        self.repaint()

    def _set_focus(self, value: str, inside: bool) -> None:
        if inside:
            self._focused_value = value
        elif self._focused_value == value:
            self._focused_value = None
        self.repaint()

    def apply_colors(self, colors: dict[str, str]) -> None:
        c = _palette(colors)
        self.colors = c
        background = c["card_alt"] if self.variant == "accent" else c["card"]
        self.configure(bg=background)
        for item in self.buttons.values():
            item.configure(highlightcolor=c["accent"])
        self.repaint()

    def repaint(self) -> None:
        c = self.colors
        selected = str(self.variable.get())
        background = c["card_alt"] if self.variant == "accent" else c["card"]
        self.configure(bg=background)
        for value, button in self.buttons.items():
            active = value == selected
            focused = value == self._focused_value
            hover = value == self._hover_value
            if self.variant == "accent":
                if active:
                    bg, fg = c["accent"], "#FFFFFF"
                    active_bg, active_fg = c["accent_hover"], "#FFFFFF"
                else:
                    bg, fg = c["card_alt"], c["text"] if hover else c["muted"]
                    active_bg, active_fg = c["card_alt"], c["text"]
                border = c["accent"] if active or focused else c["card_alt"]
            else:
                if active:
                    bg, fg = c["segment_active"], c["text"]
                    active_bg, active_fg = c["segment_active"], c["text"]
                elif hover:
                    bg, fg = c["card_alt"], c["text"]
                    active_bg, active_fg = c["card_alt"], c["text"]
                else:
                    bg, fg = c["card"], c["muted"]
                    active_bg, active_fg = c["card_alt"], c["text"]
                border = c["accent"] if active or focused else c["card"]
            button.configure(
                bg=bg,
                fg=fg,
                activebackground=active_bg,
                activeforeground=active_fg,
                highlightthickness=1,
                highlightbackground=border,
                highlightcolor=c["accent"],
                bd=0,
                relief="flat",
            )

    def set_values(self, options: Iterable[tuple[str, str]]) -> None:
        for button in self.buttons.values():
            button.destroy()
        self.buttons.clear()
        self.options = list(options)
        self._focused_value = None
        self._hover_value = None
        self._create_buttons()
        self.repaint()


def level_fraction(dbfs: float | None, *, floor: float = -60.0) -> float:
    """Нормализовать dBFS в 0..1 для полосы уровня; тишина/ошибка → 0."""
    if dbfs is None:
        return 0.0
    try:
        value = float(dbfs)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        return 0.0
    if value <= floor:
        return 0.0
    if value >= 0.0:
        return 1.0
    return max(0.0, min(1.0, (value - floor) / (0.0 - floor)))


class LevelMeter(tk.Canvas):
    """Плоская полоса уровня микрофона: track + заполнение по peak dBFS."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        colors: dict[str, str],
        width: int = 180,
        height: int = 14,
        **kwargs: Any,
    ) -> None:
        c = _palette(colors)
        super().__init__(
            parent,
            width=width,
            height=height,
            bg=c["card"],
            highlightthickness=0,
            bd=0,
            **kwargs,
        )
        self.colors = c
        self._dbfs: float | None = None
        self.bind("<Configure>", lambda _event: self._redraw())
        self._redraw()

    def set_dbfs(self, dbfs: float | None) -> None:
        self._dbfs = dbfs
        self._redraw()

    def _redraw(self) -> None:
        try:
            width = max(1, self.winfo_width())
            height = max(1, self.winfo_height())
        except tk.TclError:
            return
        self.delete("all")
        c = self.colors
        self.create_rectangle(
            0,
            0,
            width - 1,
            height - 1,
            fill=c["card_alt"],
            outline=c["control_border"],
        )
        fraction = level_fraction(self._dbfs)
        if fraction <= 0:
            return
        filled = max(2, int(round((width - 2) * fraction)))
        try:
            loud = float(self._dbfs) > -45.0
        except (TypeError, ValueError):
            loud = False
        self.create_rectangle(
            1,
            1,
            min(width - 2, 1 + filled),
            height - 2,
            fill=c["accent"] if loud else c["muted"],
            outline="",
        )
