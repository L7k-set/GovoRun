"""Трей-иконка GovoRun: три состояния (idle/recording/processing), меню и выход.

Меню: «Настройки», «Мастер настройки», «Скопировать последний текст»,
«Отменить вставку», «Выход». Левый клик по иконке идёт через скрытый
default-пункт «Старт/Стоп».

Иконки: `assets/tray_<state>_<size>.png` (detail для 24+ px, compact для
16/20 px); источник и генератор — `assets/source/` и `scripts/build_assets.py`.
"""
from __future__ import annotations

import ctypes
import logging
import threading
from collections.abc import Callable
from pathlib import Path

import pystray
from PIL import Image, ImageDraw

from core.paths import PRODUCT_NAME
from core.state import AppState
from ui.strings import t

logger = logging.getLogger(__name__)

STATE_TITLES = {
    "IDLE": t("tray.state.idle", product=PRODUCT_NAME),
    "RECORDING": t("tray.state.recording", product=PRODUCT_NAME),
    "FINALIZING": t("tray.state.processing", product=PRODUCT_NAME),
    "PROCESSING": t("tray.state.processing", product=PRODUCT_NAME),
    "TRANSCRIBING": t("tray.state.processing", product=PRODUCT_NAME),
    "INJECTING": t("tray.state.processing", product=PRODUCT_NAME),
    "ARMING": t("tray.state.recording", product=PRODUCT_NAME),
    "ERROR": t("tray.state.error", product=PRODUCT_NAME),
    "IDLE_DEFAULT": t("tray.state.idle_default", product=PRODUCT_NAME),
}
TRAY_TITLE = STATE_TITLES["IDLE"]

# Ассеты генерирует scripts/build_assets.py; в frozen-сборке папка assets
# лежит рядом с модулем (datas в build/GovoRun.spec).
ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"

# Цвета фона иконки для трёх состояний (R, G, B, A)
STATE_COLORS = {
    "IDLE": (46, 125, 91, 255),       # зелёный
    "RECORDING": (198, 55, 55, 255),  # красный
    "PROCESSING": (220, 160, 40, 255), # жёлтый
}
_STATE_ALIASES = {
    "ARMING": "RECORDING",
    "FINALIZING": "PROCESSING",
    "TRANSCRIBING": "PROCESSING",
    "INJECTING": "PROCESSING",
    "ERROR": "PROCESSING",
}


def make_icon_image(state: str = "IDLE", size: int = 64) -> Image.Image:
    """Взять PNG из assets; если ассета нет — старый runtime-fallback.

    Меню, колбэки и pystray-поток не зависят от источника картинки: эта
    функция по-прежнему возвращает готовый RGBA-объект для ``Icon.icon``.
    """
    key = _STATE_ALIASES.get(state, state)
    path = ASSETS_DIR / f"tray_{key.lower()}_{size}.png"
    try:
        with Image.open(path) as asset:
            return asset.convert("RGBA").copy()
    except (OSError, ValueError) as exc:
        logger.debug(
            "tray_asset_unavailable path=%s error=%s", path.name, type(exc).__name__
        )

    color = STATE_COLORS.get(key, STATE_COLORS["IDLE"])
    scale = size / 64
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((4 * scale, 4 * scale, 60 * scale, 60 * scale), fill=color)
    draw.ellipse((18 * scale, 18 * scale, 46 * scale, 46 * scale), fill=(255, 255, 255, 255))
    return image


def state_key(state) -> str:
    """Привести AppState/строку к ключу состояния трея."""
    name = state.value if isinstance(state, AppState) else str(state)
    return name.upper()


def _install_tolerant_filter() -> bool:
    """Разрешить создание иконки, если Windows блокирует UIPI-фильтр.

    Оборачивает `pystray._util.win32.ChangeWindowMessageFilterEx`: при
    `OSError` пишет предупреждение и возвращает успех, вместо падения всего
    трея. На здоровых машинах поведение не меняется — вызов идёт как есть.
    Возвращает True, если обёртка установлена (или уже была).
    """
    try:
        from pystray._util import win32 as pystray_win32
    except ImportError:  # не-Windows бэкенды
        return False

    current = getattr(pystray_win32, "ChangeWindowMessageFilterEx", None)
    if current is None:
        return False
    if getattr(current, "_govorun_tolerant", False):
        return True

    def tolerant_change_window_message_filter(*args, **kwargs):
        try:
            return current(*args, **kwargs)
        except OSError as exc:
            logger.warning(
                "taskbar_message_filter_blocked error=%s", type(exc).__name__
            )
            return True

    tolerant_change_window_message_filter._govorun_tolerant = True  # type: ignore[attr-defined]
    pystray_win32.ChangeWindowMessageFilterEx = (
        tolerant_change_window_message_filter
    )
    return True


# Результат первого NIM_ADD: pystray выставляет visible=True даже при отказе,
# поэтому готовность трея определяется только здесь. Event + флаг защищены
# локом: Shell_NotifyIcon вызывается в потоке pystray, wait_ready — в Tk-потоке.
_notify_add_ready = threading.Event()
_notify_add_ok = False
_notify_state_lock = threading.Lock()


def _reset_notify_icon_state() -> None:
    """Обнулить результат NIM_ADD перед созданием новой иконки."""
    global _notify_add_ok
    with _notify_state_lock:
        _notify_add_ok = False
        _notify_add_ready.clear()


def _record_notify_icon_result(code: int, ok: bool) -> None:
    """Запомнить первый NIM_ADD — единственный признак реально видимого трея."""
    global _notify_add_ok
    if code != 0:  # NIM_ADD
        return
    with _notify_state_lock:
        if _notify_add_ready.is_set():
            return  # первый результат уже зафиксирован
        _notify_add_ok = bool(ok)
        _notify_add_ready.set()


def _install_notify_icon_logging() -> bool:
    """Логировать отказ Shell при добавлении иконки (pystray его игнорирует).

    `pystray` не проверяет результат `Shell_NotifyIcon` и выставляет
    `Icon.visible = True` даже когда иконка не добавлена. Без этого лога
    «иконки нет» выглядит как успешный запуск.
    """
    try:
        from pystray._util import win32 as pystray_win32
    except ImportError:  # не-Windows бэкенды
        return False

    current = getattr(pystray_win32, "Shell_NotifyIcon", None)
    if current is None:
        return False
    if getattr(current, "_govorun_logged", False):
        return True

    notify_codes = {
        0: "NIM_ADD",
        1: "NIM_MODIFY",
        2: "NIM_DELETE",
        3: "NIM_SETFOCUS",
        4: "NIM_SETVERSION",
    }

    def logged_shell_notify_icon(code, data):
        ok = current(code, data)
        if not ok:
            # pystray объявляет Shell_NotifyIcon через windll без use_last_error,
            # поэтому ctypes.get_last_error() тут всегда 0 — читаем Win32 напрямую
            # и сразу после отказа, пока другой вызов не перезаписал last error.
            try:
                last_error = ctypes.windll.kernel32.GetLastError()
            except Exception:  # noqa: BLE001 — не-Windows бэкенд
                last_error = "unknown"
            # NIM_ADD/NIM_DELETE важны: без них иконки нет или она осталась висеть.
            # NIM_MODIFY обновляет подсказку и не влияет на видимость иконки.
            level = logger.warning if code in (0, 2) else logger.debug
            level(
                "shell_notify_icon_failed op=%s error=%s",
                notify_codes.get(code, code),
                last_error,
            )
        _record_notify_icon_result(code, ok)
        return ok

    logged_shell_notify_icon._govorun_logged = True  # type: ignore[attr-defined]
    pystray_win32.Shell_NotifyIcon = logged_shell_notify_icon
    return True


class TrayIcon:
    """Обёртка над pystray без Tk, аудио и модели."""

    def __init__(
        self,
        on_quit: Callable[[], None] | None = None,
        icon=None,
        on_copy_last: Callable[[], None] | None = None,
        on_undo_last: Callable[[], None] | None = None,
        has_last_result: Callable[[], bool] | None = None,
        on_settings: Callable[[], None] | None = None,
        on_toggle: Callable[[], None] | None = None,
        on_wizard: Callable[[], None] | None = None,
    ) -> None:
        self._on_toggle = on_toggle
        self._on_quit = on_quit
        self._on_settings = on_settings
        self._on_wizard = on_wizard
        self._on_copy_last = on_copy_last
        self._on_undo_last = on_undo_last
        self._has_last_result = has_last_result
        self._state = "IDLE"
        self._stopped = False
        _reset_notify_icon_state()
        _install_tolerant_filter()
        _install_notify_icon_logging()
        self._menu = self._build_menu()
        self._icon = icon if icon is not None else pystray.Icon(
            PRODUCT_NAME,
            make_icon_image(),
            TRAY_TITLE,
            menu=self._menu,
        )

    @property
    def menu(self):
        """Меню трея (для тестов и будущей настройки)."""
        return self._menu

    def _build_menu(self):
        """Меню: настройки, последний результат, отмена вставки, выход.

        Скрытый default-пункт обрабатывает левый клик по иконке: pystray
        вызывает его через ``menu(icon)``, но в видимое меню он не попадает.
        """
        return pystray.Menu(
            pystray.MenuItem(
                "Старт/Стоп", self._toggle, default=True, visible=False
            ),
            pystray.MenuItem(t("tray.settings"), self._open_settings),
            pystray.MenuItem(t("tray.wizard"), self._open_wizard),
            pystray.MenuItem(
                t("tray.copy_last"),
                self._copy_last,
                enabled=self._last_result_available,
            ),
            pystray.MenuItem(
                t("tray.undo"),
                self._undo_last,
                enabled=self._last_result_available,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(t("tray.exit"), self._quit),
        )

    def _toggle(self, icon=None, item=None) -> None:
        """Левый клик по иконке: только колбэк приложения, без Tk в этом потоке."""
        callback = self._on_toggle
        if callback is None:
            return
        try:
            callback()
        except Exception as exc:  # noqa: BLE001 — трей не должен падать
            logger.error("tray_toggle_callback_failed error=%s", type(exc).__name__)

    def _open_settings(self, icon=None, item=None) -> None:
        """Пункт «Настройки»: только колбэк приложения, без Tk в этом потоке."""
        if self._on_settings is None:
            return
        try:
            self._on_settings()
        except Exception:  # noqa: BLE001 — меню не должно ронять трей
            logger.exception("tray_settings_callback_failed")

    def _open_wizard(self, icon=None, item=None) -> None:
        """Пункт «Мастер настройки»: только колбэк, без Tk в потоке pystray."""
        if self._on_wizard is None:
            return
        try:
            self._on_wizard()
        except Exception:  # noqa: BLE001 — меню не должно ронять трей
            logger.exception("tray_wizard_callback_failed")

    def _last_result_available(self, *_args) -> bool:
        """Есть ли последний результат; без предиката — пункты активны."""
        predicate = self._has_last_result
        if predicate is None:
            return True
        try:
            return bool(predicate())
        except Exception:  # noqa: BLE001
            logger.debug("tray_last_result_check_failed")
            return False

    def _copy_last(self, icon=None, item=None) -> None:
        self._invoke_last("copy_last", self._on_copy_last)

    def _undo_last(self, icon=None, item=None) -> None:
        self._invoke_last("undo_last", self._on_undo_last)

    def _invoke_last(self, name: str, callback) -> None:
        """Пункт меню мог остаться активным без результата — уведомляем."""
        if callback is None:
            self.notify(t("tray.no_last"))
            return
        try:
            callback()
        except Exception:
            logger.exception("tray_%s_callback_failed", name)

    @property
    def state(self) -> str:
        return self._state

    def set_state(self, state) -> None:
        """Сменить иконку и title; ошибки не роняют трей."""
        key = state_key(state)
        self._state = key
        title = STATE_TITLES.get(key, STATE_TITLES["IDLE"])
        try:
            self._icon.icon = make_icon_image(key)
            self._icon.title = title
            self._icon.update_menu()
        except Exception as exc:
            logger.debug("tray_set_state_failed error=%s", type(exc).__name__)

    def notify(self, message: str) -> None:
        """Уведомление об ошибке, если бэкенд его поддерживает."""
        try:
            self._icon.notify(message, PRODUCT_NAME)
        except Exception as exc:
            logger.debug("tray_notify_unavailable error=%s", type(exc).__name__)

    def _quit(self, icon: pystray.Icon, item: pystray.MenuItem | None = None) -> None:
        if self._on_quit is not None:
            try:
                self._on_quit()
            except Exception:
                logger.exception("tray_quit_callback_failed")
        self.stop()

    def wait_ready(self, timeout_s: float = 2.5) -> bool:
        """True, если первый NIM_ADD действительно добавил иконку.

        pystray молча ставит ``visible=True`` при отказе Shell, поэтому
        ``visible``/``run_detached`` здесь не признаки готовности.
        """
        if not _notify_add_ready.wait(timeout_s):
            return False
        with _notify_state_lock:
            return _notify_add_ok

    def run(self) -> None:
        """Блокирующий цикл трея — запасной путь, когда Tk недоступен."""
        self._icon.run()

    def run_detached(self) -> None:
        """pystray в своём потоке: главный поток остаётся Tk ``mainloop``."""
        self._icon.run_detached()

    def stop(self) -> None:
        """Снять иконку; повторный вызов безопасен (menu и finally)."""
        if self._stopped:
            return
        self._stopped = True
        try:
            self._icon.stop()
        except Exception as exc:  # noqa: BLE001 — трей уже мог умереть
            logger.debug("tray_stop_failed error=%s", type(exc).__name__)
