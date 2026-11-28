"""Модальный диалог явной загрузки модели.

Сеть не трогается при импорте и при открытии окна: запрос начинается только
по кнопке «Скачать». Работа идёт в потоке, в Tk результаты возвращаются через
``after``. Модель после загрузки НЕ запускается — только проверяются файлы.
"""
from __future__ import annotations

import threading
import tkinter as tk
from tkinter import messagebox, ttk

from core import model_download as download_api
from core import paths
from ui.strings import t


def format_mb(byte_count: int) -> str:
    """Размер комплекта в МБ для подписи и прогресса."""
    return f"{max(0, int(byte_count)) / (1024 * 1024):.0f}"


class ModelDownloadDialog:
    """Диалог с прогрессом, отменой и офлайн-инструкцией."""

    def __init__(self, parent: tk.Misc | None = None) -> None:
        self.parent = parent
        self.top = tk.Toplevel(parent) if parent is not None else tk.Toplevel()
        self.top.title(t("dialog.model_download.title"))
        self.top.resizable(False, False)
        if parent is not None:
            self.top.transient(parent)
        self.top.grab_set()

        self.cancelled = threading.Event()
        self.result = False
        self._busy = False
        try:
            self.total_size = int(
                download_api.validate_manifest(download_api.load_manifest())["total_size"]
            )
        except Exception:  # noqa: BLE001 — подпись не должна ломать диалог
            self.total_size = 0

        frame = ttk.Frame(self.top, padding=16)
        frame.grid(row=0, column=0, sticky="nsew")
        self.top.columnconfigure(0, weight=1)
        self.top.rowconfigure(0, weight=1)

        ttk.Label(frame, text=t("dialog.model_download.subtitle"), wraplength=420).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 6)
        )
        ttk.Label(frame, text=t("dialog.model_download.description"), wraplength=420).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(0, 6)
        )
        ttk.Label(frame, text=t("dialog.model_download.size"), wraplength=420).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(0, 10)
        )

        self.progress = ttk.Progressbar(frame, mode="determinate", maximum=100, length=400)
        self.progress.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        self.status = tk.StringVar(value=t("status.model_download.idle"))
        ttk.Label(frame, textvariable=self.status, wraplength=420).grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(0, 12)
        )

        actions = ttk.Frame(frame)
        actions.grid(row=5, column=0, columnspan=2, sticky="ew")
        self.download_button = ttk.Button(
            actions, text=t("button.download_model"), command=self._on_download
        )
        self.download_button.pack(side="left", padx=(0, 8))
        self.cancel_button = ttk.Button(
            actions, text=t("button.cancel"), command=self._on_cancel
        )
        self.cancel_button.pack(side="left", padx=(0, 8))
        ttk.Button(
            actions,
            text=t("dialog.model_download.offline"),
            command=self._show_offline,
        ).pack(side="left")

        self.top.protocol("WM_DELETE_WINDOW", self._on_close)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.download_button.configure(state="disabled" if busy else "normal")
        self.cancel_button.configure(state="normal" if busy else "disabled")

    def _show_offline(self) -> None:
        messagebox.showinfo(
            t("dialog.model_download.offline"),
            t("dialog.model_download.offline_text"),
            parent=self.top,
        )

    def _on_download(self) -> None:
        if self._busy:
            return
        self._set_busy(True)
        self.cancelled.clear()
        self.status.set(
            t("status.model_download.working").format(
                done="0",
                total=format_mb(self.total_size) if self.total_size else "…",
            )
        )
        threading.Thread(target=self._worker, daemon=True).start()

    def _on_cancel(self) -> None:
        if not self._busy:
            return
        self.cancelled.set()
        self.status.set(t("status.model_download.cancelled"))

    def _on_close(self) -> None:
        if self._busy:
            self.cancelled.set()
            return
        self.top.grab_release()
        self.top.destroy()

    def _progress(self, done: int, total: int, _name: str) -> None:
        """Вызывается из потока загрузки; в Tk только через after."""
        try:
            self.top.after(
                0,
                lambda: self.status.set(
                    t("status.model_download.working").format(
                        done=format_mb(done), total=format_mb(total)
                    )
                ),
            )
        except tk.TclError:
            pass

    def _worker(self) -> None:
        ok = False
        error: str | None = None
        try:
            manifest = download_api.load_manifest()
            destination = download_api.download_model(
                paths.model_dir(),
                manifest,
                progress=self._progress,
                cancel=self.cancelled.is_set,
            )
            from scripts.check_model import check_model

            ok = bool(check_model(destination, quick=True).ok)
        except download_api.ModelDownloadCancelled:
            error = None
        except Exception as exc:  # noqa: BLE001 — в UI только тип ошибки
            error = type(exc).__name__

        def finish() -> None:
            if not self.top.winfo_exists():
                return
            self._set_busy(False)
            self.progress["value"] = 100 if ok else 0
            if error is not None:
                self.status.set(t("status.model_download.failed", error=error))
            elif self.cancelled.is_set():
                self.status.set(t("status.model_download.cancelled"))
            elif ok:
                self.status.set(t("status.model_download.done"))
                self.result = True
            else:
                self.status.set(t("status.model_download.check_failed"))

        try:
            self.top.after(0, finish)
        except tk.TclError:
            pass

    def show(self) -> bool:
        """Показать модально; True — модель загружена и прошла быструю проверку."""
        self.top.wait_window(self.top)
        return self.result


def open_model_download_dialog(parent: tk.Misc | None = None) -> bool:
    return ModelDownloadDialog(parent).show()
