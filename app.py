#!/usr/bin/env python3
"""Единая точка входа GovoRun: хоткеи → контроллер → трей → Tk-цикл.

Порядок: один экземпляр → логи → DPI → скрытый Tk-root → конфиг →
аудио/хоткеи/контроллер → трей в отдельном потоке → `root.mainloop()` → очистка.
Tk живёт только в главном потоке: колбэки трея кладут команды в `ui_queue`,
а `drain_ui()` разбирает её по `after(50)`. Без Tk (основной `.venv`) остаётся
прежний блокирующий `tray.run()` — окно настроек там недоступно.
`--debug` включает DEBUG-уровень логов для отладочного запуска с консолью.
"""
from __future__ import annotations

import argparse
import ctypes
import logging
import queue
import threading

from core import config, history, paths
from core.errors import AppError
from core.events import CopyLast, Quit, SessionAbort, SessionRestored, Toggle, UndoLast
from core.logging_setup import init_logging, shutdown_logging
from core.state import Controller
from engines.gigaam import GigaAMEngine
from inject.orchestrator import Injector
from inject.profiles import ProfileRules
from postprocess.pipeline import TextPipeline
from ui import wizard
from ui.strings import t
from ui.tray import TrayIcon
from winplat import autostart, shortcuts
from winplat.dpi import set_per_monitor_v2
from winplat.hooks_watchdog import HookWatchdog
from winplat.power import SessionWatcher

logger = logging.getLogger(__name__)

MB_OK = 0x00000000
MB_ICONINFORMATION = 0x00000040

# Период опроса ui_queue в главном потоке: трей не ждёт дольше 50 мс.
UI_POLL_MS = 50
# Мастер появляется после того, как трей и Tk-цикл уже запущены.
WIZARD_DELAY_MS = 300
# Ждём результат первого NIM_ADD: без иконки приложение не остаётся в фоне.
TRAY_READY_TIMEOUT_S = 2.5
TRAY_UNAVAILABLE_MESSAGE = (
    "Не удалось создать значок {product} в области уведомлений. "
    "Приложение будет закрыто. Подробности — в logs\\app.log."
)
# Mandatory label SID → понятный уровень. Всё остальное считаем unknown.
INTEGRITY_BY_SID = {
    "S-1-16-4096": "low",
    "S-1-16-8192": "medium",
}


def integrity_level_from_sid(sid: object) -> str:
    """Чистое превращение SID уровня целостности в low/medium/unknown."""
    if not isinstance(sid, str):
        return "unknown"
    return INTEGRITY_BY_SID.get(sid.strip().upper(), "unknown")


def current_integrity_level() -> str:
    """Уровень целостности текущего процесса (TokenIntegrityLevel)."""
    try:
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        advapi32 = ctypes.windll.advapi32
        ptr = ctypes.POINTER(ctypes.c_void_p)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        advapi32.OpenProcessToken.argtypes = [ctypes.c_void_p, wintypes.DWORD, ptr]
        advapi32.GetTokenInformation.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        advapi32.ConvertSidToStringSidW.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.LPWSTR),
        ]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]

        token = ctypes.c_void_p()
        # TOKEN_QUERY = 0x0008; OpenProcessToken(GetCurrentProcess(), ...)
        if not advapi32.OpenProcessToken(
            kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)
        ):
            return "unknown"
        try:
            size = wintypes.DWORD(0)
            # TokenIntegrityLevel = 25; сначала узнаём размер буфера.
            advapi32.GetTokenInformation(token, 25, None, 0, ctypes.byref(size))
            buffer = (ctypes.c_ubyte * size.value)()
            if not advapi32.GetTokenInformation(
                token, 25, buffer, size.value, ctypes.byref(size)
            ):
                return "unknown"
            sid = wintypes.LPWSTR()
            if not advapi32.ConvertSidToStringSidW(
                ctypes.cast(buffer, ptr)[0], ctypes.byref(sid)
            ):
                return "unknown"
            try:
                return integrity_level_from_sid(sid.value)
            finally:
                kernel32.LocalFree(sid)
        finally:
            kernel32.CloseHandle(token)
    except Exception as exc:  # noqa: BLE001 — диагностика не роняет запуск
        logger.debug("integrity_probe_failed error=%s", type(exc).__name__)
        return "unknown"


def show_tray_unavailable(root) -> None:
    """Модальное сообщение в Tk-потоке; импорт Tk — только по требованию."""
    try:
        import tkinter.messagebox as messagebox

        messagebox.showerror(
            paths.PRODUCT_NAME,
            TRAY_UNAVAILABLE_MESSAGE.format(product=paths.PRODUCT_NAME),
            parent=root,
        )
    except Exception as exc:  # noqa: BLE001 — диалог не должен мешать выходу
        logger.debug("tray_error_dialog_failed error=%s", type(exc).__name__)


def wait_for_tray_exit(stop_event: threading.Event) -> None:
    """Без Tk: спать до «Выход» из трея (отдельная функция для тестов)."""
    stop_event.wait()


def window_alive(window) -> bool:
    """Окно Tk ещё существует? Мёртвое/чужое окно не роняет проверку."""
    try:
        return bool(window.window.winfo_exists())
    except Exception:  # noqa: BLE001 — окно могло умереть
        return False


def create_ui_root():
    """Создать скрытый Tk-root до pystray; None — если Tk в этом окружении нет.

    Отдельная функция, чтобы тесты подменяли её без реального окна: `main()`
    получает объект с `after/mainloop/quit/destroy` и не знает про tkinter.
    """
    try:
        import tkinter as tk
    except ImportError as exc:  # основной .venv без Tk — живём на трее
        logger.warning("tk_unavailable error=%s", type(exc).__name__)
        return None
    try:
        root = tk.Tk()
    except Exception as exc:  # noqa: BLE001 — нет desktop/дисплея
        logger.warning("tk_root_failed error=%s", type(exc).__name__)
        return None
    root.withdraw()
    return root


def open_settings_window(root, on_close, *, settings=None, on_saved=None):
    """Открыть SettingsWindow в скрытом root; импорт UI — только по требованию.

    В основном `.venv` нет tkinter, поэтому `import app` и smoke не должны
    тянуть `ui.settings` на старте. `on_saved` получает SettingsDraft уже
    после атомарной записи config; app применяет настройки на лету.
    """
    from ui.settings import open_settings

    return open_settings(
        parent=root,
        settings=settings,
        on_saved=on_saved,
        on_close=on_close,
    )


def open_wizard(root, settings, on_done, on_close):
    """Открыть мастера; импорт Tk-UI — только по требованию и только в Tk-ветке.

    Отдельная функция позволяет тестам подменить окно без tkinter/real desktop.
    """
    from ui.wizard_ui import open_wizard as show_wizard

    return show_wizard(
        root, settings=settings, on_done=on_done, on_close=on_close
    )


def create_indicator(parent):
    """Создать индикатор в Tk-ветке; импорт Tk-UI — только по требованию.

    Отдельная функция позволяет тестам подменить окно без настоящего Tk-root.
    """
    if not callable(getattr(parent, "winfo_id", None)):
        # Подмена root в тестах — не настоящий Tk; окно создавать нельзя.
        return None
    from ui.indicator import IndicatorWindow

    return IndicatorWindow(parent)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=f"{paths.PRODUCT_NAME} (stage 1B)"
    )
    parser.add_argument(
        "--autostart",
        action="store_true",
        help="запуск из автозапуска Windows",
    )
    parser.add_argument(
        "--no-ui",
        action="store_true",
        help="работать без Tk и мастера первого запуска",
    )
    parser.add_argument(
        "--quit",
        action="store_true",
        help="попросить запущенный GovoRun завершиться",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="подробный лог уровня DEBUG (отладочный запуск с консолью)",
    )
    return parser.parse_args()


def enable_debug_logging() -> None:
    """Включить DEBUG для корневого логера и всех его обработчиков."""
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)
    for handler in root_logger.handlers:
        handler.setLevel(logging.DEBUG)
    logger.debug("debug_mode_enabled")


def notify_already_running() -> None:
    """Второй процесс: одно сообщение, без трея и хуков."""
    message = f"{paths.PRODUCT_NAME} уже запущен."
    try:
        ctypes.windll.user32.MessageBoxW(
            None,
            message,
            paths.PRODUCT_NAME,
            MB_OK | MB_ICONINFORMATION,
        )
    except Exception as exc:  # noqa: BLE001 — диалог не должен мешать выходу
        logger.debug(
            "already_running_dialog_failed error=%s", type(exc).__name__
        )


def main() -> int:
    from audio.capture import AudioCapture
    from winplat.hotkeys import HotkeyManager
    from winplat.single_instance import SingleInstance
    from winplat.sounds import sounds_from_config

    args = parse_args()
    if getattr(args, "quit", False) is True:
        try:
            from winplat.quit_signal import request_quit

            request_quit()
        except Exception as exc:  # noqa: BLE001 — установщик не должен падать из-за IPC
            logger.debug("quit_signal_failed error=%s", type(exc).__name__)
        return 0

    instance = SingleInstance()

    if not instance.acquire():
        # Второй процесс всё равно инициализирует логи, чтобы оставить запись.
        init_logging()
        if getattr(args, "debug", False) is True:
            enable_debug_logging()
        logger.info("already_running")
        notify_already_running()
        return 0

    audio = None
    hotkeys = None
    controller = None
    watcher = None
    engine = None
    watchdog = None
    tray = None
    quit_listener = None
    root = None
    indicator = None
    _wizard_window = None
    try:
        init_logging()
        if getattr(args, "debug", False) is True:
            enable_debug_logging()
        # DPI-awareness — до pystray/TrayIcon; иначе иконка мыльная на 125–200%.
        try:
            set_per_monitor_v2()
        except Exception as exc:  # noqa: BLE001 — DPI не обязателен
            logger.debug("dpi_setup_failed error=%s", type(exc).__name__)
        # Скрытый root и очередь tray→UI создаются до трея: его колбэки только
        # кладут команды, а Tk-вызовы делает главный поток в drain_ui().
        root = None if getattr(args, "no_ui", False) is True else create_ui_root()
        ui_queue: queue.Queue[object] = queue.Queue()
        quit_event = threading.Event()
        settings_windows: list = []

        def on_quit_signal() -> None:
            logger.info("quit_signal_received")
            ui_queue.put("quit")
            quit_event.set()

        try:
            from winplat.quit_signal import QuitListener

            quit_listener = QuitListener()
            quit_listener.start(on_quit_signal)
        except Exception as exc:  # noqa: BLE001 — IPC не должен мешать запуску
            logger.warning("quit_listener_failed error=%s", type(exc).__name__)
        if root is not None:
            # Индикатор живёт в Tk-ветке, до mainloop; без Tk — не создаётся.
            try:
                indicator = create_indicator(root)
            except Exception as exc:  # noqa: BLE001 — трей живёт и без индикатора
                indicator = None
                logger.warning(
                    "indicator_window_failed error=%s", type(exc).__name__
                )
        if root is None:
            reason = "no_ui_flag" if getattr(args, "no_ui", False) is True else "no_tk"
            logger.info("ui_disabled reason=%s", reason)
        else:
            logger.info("ui_root_ready")
        if getattr(args, "autostart", False):
            logger.info("autostart_launch")
        try:
            autostart.sync()
        except Exception as exc:  # noqa: BLE001 — реестр может быть недоступен
            logger.debug("autostart_sync_failed error=%s", type(exc).__name__)
        try:
            shortcuts.sync_desktop()
        except Exception as exc:  # noqa: BLE001 — ярлык не должен мешать старту
            logger.debug("desktop_sync_failed error=%s", type(exc).__name__)
        logger.info("app_started")
        process_integrity = current_integrity_level()
        logger.info("process_integrity level=%s", process_integrity)
        try:
            settings = config.load()
        except (AppError, OSError) as exc:
            logger.exception("config_load_failed detail=%s", getattr(exc, "detail", type(exc).__name__))
            settings = config.default_config()

        if indicator is not None:
            try:
                indicator.set_theme((settings.get("ui", {}) or {}).get("theme", "system"))
            except Exception as exc:  # noqa: BLE001 — индикатор не обязателен
                logger.warning("indicator_theme_failed error=%s", type(exc).__name__)

        audio_cfg = settings.get("audio", {}) or {}
        audio = AudioCapture(
            device=audio_cfg.get("device"),
            device_hostapi=audio_cfg.get("device_hostapi"),
            prefer_communication_device=bool(
                audio_cfg.get("prefer_communication_device", True)
            ),
        )
        logger.info(
            "audio_device_config device=%s hostapi=%s prefer_communication=%s",
            audio_cfg.get("device") or "default",
            audio_cfg.get("device_hostapi") or "any",
            bool(audio_cfg.get("prefer_communication_device", True)),
        )
        hotkeys = HotkeyManager()
        sounds = sounds_from_config(settings)
        logger.info("sounds_enabled=%s", sounds.enabled)
        engine = GigaAMEngine(
            model_dir=paths.model_dir(),
            threads=int(settings.get("stt", {}).get("threads", 0) or 0),
        )
        # Модель грузится только при первом распознавании: трей готов сразу.
        logger.info(
            "stt_engine_configured model=%s threads=%d",
            engine.model_dir.name,
            engine.threads,
        )
        pipeline = TextPipeline.from_config(settings)
        logger.info(
            "text_pipeline_ready dictionary=%s entries=%d fillers=%s profile=%s",
            bool(pipeline.dictionary),
            len(pipeline.dictionary),
            pipeline.fillers_level,
            pipeline.profile,
        )
        controller_ref: list[Controller] = []
        injector_ref: list[Injector] = []

        def sync_input_block() -> None:
            """Пока открыты настройки/мастер, PTT и tray-toggle не работают."""
            if controller_ref:
                controller_ref[0].set_input_blocked(
                    bool(settings_windows or _wizard_window)
                )

        def post_toggle() -> None:
            # Поток pystray: только очередь контроллера, ни одного Tk-вызова.
            if controller_ref:
                controller_ref[0].post(Toggle())

        def post_copy_last() -> None:
            if controller_ref:
                controller_ref[0].post(CopyLast())

        def post_undo_last() -> None:
            if controller_ref:
                controller_ref[0].post(UndoLast())

        def last_result_available() -> bool:
            return bool(injector_ref) and injector_ref[0].has_last_result

        def on_quit() -> None:
            logger.info("quit_requested")
            if controller_ref:
                controller_ref[0].post(Quit())
            # Только очередь/событие: Tk-вызовы из потока pystray запрещены.
            ui_queue.put("quit")
            quit_event.set()

        def on_settings() -> None:
            # Вызывается из потока pystray — без единого обращения к Tk.
            logger.info("settings_requested")
            ui_queue.put("settings")

        def on_wizard() -> None:
            # Повторный запуск мастера из трея; Tk-вызовы делает drain_ui().
            logger.info("wizard_requested")
            ui_queue.put("wizard")

        tray = TrayIcon(
            on_quit=on_quit,
            on_settings=on_settings,
            on_wizard=on_wizard,
            on_copy_last=post_copy_last,
            on_undo_last=post_undo_last,
            has_last_result=last_result_available,
            on_toggle=post_toggle,
        )
        injection_cfg = settings.get("injection", {}) or {}
        raw_sensitive = injection_cfg.get("sensitive_apps")
        sensitive_apps = raw_sensitive if isinstance(raw_sensitive, list) else []
        profile_rules = ProfileRules.from_config(settings)
        injector = Injector(
            sensitive_apps=sensitive_apps,
            profile_rules=profile_rules,
            notify=tray.notify,
        )
        injector_ref.append(injector)
        logger.info("injection_sensitive_apps count=%d", len(sensitive_apps))
        logger.info(
            "injection_profiles enabled=%s overrides=%d warnings=%d",
            profile_rules.enabled,
            len(profile_rules.overrides),
            profile_rules.warnings,
        )

        def on_text(text: str) -> None:
            # Только отладочный вывод: вставку и буфер ведёт Injector.
            try:
                print(f"TEXT: {text}", flush=True)
            except Exception as exc:  # noqa: BLE001 — консоли может не быть
                logger.warning("stdout_text_failed error=%s", type(exc).__name__)

        def on_injected(text: str) -> None:
            """Opt-in история: только после удачной вставки, без текста в лог."""
            try:
                cfg = config.load()
                history.append(cfg, text)
            except Exception as exc:  # noqa: BLE001 — история не роняет приложение
                logger.warning("history_append_failed error=%s", type(exc).__name__)

        def on_error(exc: BaseException) -> None:
            # В лог — только тип, пользователю — понятное сообщение.
            logger.warning("app_error type=%s", type(exc).__name__)
            message = getattr(exc, "user_message", None) or str(exc)
            try:
                tray.notify(str(message))
            except Exception as notify_exc:  # noqa: BLE001
                logger.debug(
                    "tray_notify_failed error=%s", type(notify_exc).__name__
                )

        def on_state(state) -> None:
            """Колбэк контроллера (чужой поток): трей + очередь для Tk."""
            try:
                tray.set_state(state)
            except Exception as exc:  # noqa: BLE001 — трей не должен ронять логику
                logger.warning("tray_set_state_failed error=%s", type(exc).__name__)
            ui_queue.put(("indicator", state))

        controller = Controller(
            audio=audio,
            sounds=sounds,
            engine=engine,
            injector=injector,
            on_state=on_state,
            on_text=on_text,
            on_injected=on_injected,
            on_error=on_error,
            postprocess=pipeline.process_result,
            max_events=32,
            max_chunk_seconds=int(
                settings.get("stt", {}).get("max_chunk_seconds", 24) or 24
            ),
            unload_after_minutes=int(
                settings.get("stt", {}).get("unload_after_minutes", 0) or 0
            ),
            detect_muted_mic=bool(audio_cfg.get("detect_muted_mic", True)),
        )
        controller_ref.append(controller)
        hotkeys.register(settings, controller.post)
        controller.start()
        watchdog = HookWatchdog(hotkeys, on_error=on_error, interval_s=30.0)
        watchdog.start()

        # Мастер живёт в Tk-потоке; колбэки трея сюда не попадают напрямую.
        def on_wizard_done(result) -> None:
            """Finish мастера: применить P0, хоткеи и аудио, снять ссылку."""
            nonlocal settings, _wizard_window
            settings = result if isinstance(result, dict) else config.load()
            logger.info("wizard_finished")
            try:
                hotkeys.unregister_all()
                hotkeys.register(settings, controller.post)
            except Exception:  # noqa: BLE001 — приложение живёт без новых хуков
                logger.exception("wizard_hotkeys_apply_failed")
                try:
                    tray.notify("Не удалось применить хоткеи — перезапустите GovoRun")
                except Exception as notify_exc:  # noqa: BLE001
                    logger.debug("tray_notify_failed error=%s", type(notify_exc).__name__)

            audio_cfg = settings.get("audio", {}) or {}
            if audio is not None:
                stream = getattr(audio, "stream", None) or getattr(audio, "_stream", None)
                if stream or getattr(audio, "is_open", False):
                    logger.info("wizard_audio_update_deferred reason=stream_open")
                    try:
                        tray.notify("Новое устройство микрофона применится после перезапуска")
                    except Exception as notify_exc:  # noqa: BLE001
                        logger.debug(
                            "tray_notify_failed error=%s", type(notify_exc).__name__
                        )
                else:
                    try:
                        audio.apply_settings(
                            device=audio_cfg.get("device"),
                            device_hostapi=audio_cfg.get("device_hostapi"),
                            prefer_communication_device=bool(
                                audio_cfg.get("prefer_communication_device", True)
                            ),
                        )
                        logger.info(
                            "audio_device_updated device=%s hostapi=%s prefer_communication=%s",
                            audio_cfg.get("device") or "default",
                            audio_cfg.get("device_hostapi") or "any",
                            bool(audio_cfg.get("prefer_communication_device", True)),
                        )
                    except Exception:  # noqa: BLE001 — старый аудиоконтекст остаётся
                        logger.exception("wizard_audio_update_failed")
            _wizard_window = None
            sync_input_block()
            try:
                tray.notify("GovoRun готов")
            except Exception as notify_exc:  # noqa: BLE001
                logger.debug("tray_notify_failed error=%s", type(notify_exc).__name__)

        def on_wizard_close(_payload=None) -> None:
            """Escape/крестик: destroy + выход, если мастер не был завершён.

            При ``wizard_completed=True`` это повторный запуск из трея: окно
            закрывается, приложение продолжает жить. Флаг/конфиг не трогаем.
            """
            nonlocal _wizard_window
            current = _wizard_window
            _wizard_window = None
            sync_input_block()
            if current is not None:
                try:
                    current.destroy()
                except Exception as exc:  # noqa: BLE001 — окно уже могло умереть
                    logger.debug("wizard_destroy_failed error=%s", type(exc).__name__)
            if wizard.should_show(settings):
                logger.info("wizard_closed_before_finish")
                ui_queue.put("quit")
                quit_event.set()
            else:
                logger.info("wizard_closed")

        def notify_conflict(message: str) -> None:
            """Понятное уведомление, если трей недоступен — не роняем UI."""
            try:
                tray.notify(message)
            except Exception as notify_exc:  # noqa: BLE001
                logger.debug("tray_notify_failed error=%s", type(notify_exc).__name__)

        def show_wizard_window() -> None:
            """Открыть (или поднять) мастер; повторный запуск не гейтится флагом."""
            nonlocal _wizard_window
            if root is None:
                return
            # Настройки и мастер не открываются одновременно: поднимаем
            # существующее окно, не закрывая его и не теряя правки.
            if settings_windows:
                current = settings_windows[0]
                if window_alive(current):
                    try:
                        current.show()
                    except Exception as exc:  # noqa: BLE001 — окно мертво
                        logger.debug(
                            "settings_show_failed error=%s", type(exc).__name__
                        )
                        settings_windows.clear()
                    else:
                        logger.info("ui_conflict active=settings requested=wizard")
                        notify_conflict(t("tray.conflict.settings_open"))
                        return
                else:
                    settings_windows.clear()
            if _wizard_window is not None:
                try:
                    _wizard_window.show()
                    return
                except Exception as exc:  # noqa: BLE001 — окно могло умереть
                    logger.debug("wizard_show_failed error=%s", type(exc).__name__)
                    _wizard_window = None
            try:
                if not root.winfo_exists():
                    return
            except Exception as exc:  # noqa: BLE001 — root мог быть уничтожен
                logger.debug("wizard_root_probe_failed error=%s", type(exc).__name__)
                return
            try:
                _wizard_window = open_wizard(
                    root,
                    settings=settings,
                    on_done=on_wizard_done,
                    on_close=on_wizard_close,
                )
                sync_input_block()
            except Exception:  # noqa: BLE001 — трей/приложение живут без мастера
                logger.exception("wizard_window_failed")
                try:
                    tray.notify("Не удалось открыть мастер первого запуска")
                except Exception as notify_exc:  # noqa: BLE001
                    logger.debug("tray_notify_failed error=%s", type(notify_exc).__name__)

        def maybe_show_wizard() -> None:
            """Один вызов на запуск: показать мастер, если флаг не выставлен."""
            if settings_windows:
                # Второе окно не открываем: мастер покажется при следующем
                # запуске, флаг wizard_completed намеренно не трогаем.
                logger.info("wizard_auto_skipped reason=settings_open")
                return
            if wizard.should_show(settings):
                show_wizard_window()

        # Блокировка/UAC/сон/RDP/завершение Windows: только публикация событий,
        # без аудио и UI в колбэках (они идут из потока watcher).
        def on_abort(reason: str) -> None:
            logger.info("session_abort_posted reason=%s", reason)
            try:
                hotkeys.reset_state()
            except Exception as exc:  # noqa: BLE001
                logger.debug("hotkeys_abort_reset_failed error=%s", type(exc).__name__)
            controller.post(SessionAbort(reason))

        def on_restore() -> None:
            logger.info("session_restore_posted")
            controller.post(SessionRestored())
            try:
                hotkeys.reset_state()
                restored = hotkeys.restart(attempts=1)
            except Exception as exc:
                # Без хуков приложение живо и выходит по трею, поэтому не падаем.
                logger.warning(
                    "hotkeys_restart_failed error=%s", type(exc).__name__
                )
                restored = False
            if not restored and watchdog is not None:
                # Пусть watchdog попробует полный цикл с backoff.
                watchdog.trigger()

        def on_shutdown(reason: str) -> None:
            # Завершение Windows: не блокируем shutdown, только публикуем и
            # снимаем трей; главный поток выходит из mainloop по ui_queue.
            logger.info("session_shutdown reason=%s", reason)
            controller.post(SessionAbort(reason))
            ui_queue.put("quit")
            quit_event.set()
            try:
                tray.stop()
            except Exception as exc:
                logger.debug("tray_stop_error error=%s", type(exc).__name__)

        watcher = SessionWatcher(
            on_abort=on_abort,
            on_restore=on_restore,
            on_shutdown=on_shutdown,
        )
        watcher.start()

        def close_settings(window) -> None:
            """on_close окна: снять ссылку, уничтожить Toplevel и вернуть hotkeys."""
            settings_windows.clear()
            try:
                window.destroy()
            except Exception as exc:  # noqa: BLE001 — окно уже могло умереть
                logger.debug(
                    "settings_destroy_failed error=%s", type(exc).__name__
                )
            sync_input_block()

        def apply_saved_settings(_draft=None) -> None:
            """Применить сохранённые настройки без перезапуска приложения."""
            nonlocal settings, pipeline
            try:
                new_settings = config.load()
            except Exception as exc:  # noqa: BLE001 — окно уже сохранило файл
                logger.warning(
                    "settings_reload_failed error=%s", type(exc).__name__
                )
                return
            settings = new_settings
            logger.info("settings_applied_live")

            if indicator is not None:
                try:
                    indicator.set_theme(
                        (settings.get("ui", {}) or {}).get("theme", "system")
                    )
                except Exception as exc:  # noqa: BLE001 — индикатор не обязателен
                    logger.warning(
                        "indicator_theme_failed error=%s", type(exc).__name__
                    )

            try:
                hotkeys.unregister_all()
                hotkeys.register(settings, controller.post)
            except Exception:
                logger.exception("settings_hotkeys_apply_failed")
                try:
                    tray.notify("Не удалось применить хоткеи — перезапустите GovoRun")
                except Exception as notify_exc:  # noqa: BLE001
                    logger.debug("tray_notify_failed error=%s", type(notify_exc).__name__)

            try:
                sounds.enabled = bool(
                    (settings.get("ui", {}) or {}).get("sounds", True)
                )
            except Exception:
                logger.exception("settings_sounds_apply_failed")

            audio_cfg = settings.get("audio", {}) or {}
            if audio is not None:
                try:
                    applied = audio.apply_settings(
                        device=audio_cfg.get("device"),
                        device_hostapi=audio_cfg.get("device_hostapi"),
                        prefer_communication_device=bool(
                            audio_cfg.get("prefer_communication_device", True)
                        ),
                    )
                    if not applied:
                        logger.info("settings_audio_update_deferred reason=stream_open")
                except Exception:
                    logger.exception("settings_audio_apply_failed")

            try:
                pipeline = TextPipeline.from_config(settings)
                stt_cfg = settings.get("stt", {}) or {}
                engine.apply_threads(int(stt_cfg.get("threads", 0) or 0))
                if controller_ref:
                    controller_ref[0].apply_settings(
                        postprocess=pipeline.process_result,
                        max_chunk_seconds=int(
                            stt_cfg.get("max_chunk_seconds", 24) or 24
                        ),
                        unload_after_minutes=int(
                            stt_cfg.get("unload_after_minutes", 0) or 0
                        ),
                        detect_muted_mic=bool(audio_cfg.get("detect_muted_mic", True)),
                    )
            except Exception:
                logger.exception("settings_pipeline_apply_failed")

            try:
                injection_cfg = settings.get("injection", {}) or {}
                raw_sensitive = injection_cfg.get("sensitive_apps")
                sensitive_apps = (
                    raw_sensitive if isinstance(raw_sensitive, list) else []
                )
                if injector_ref:
                    injector_ref[0].apply_settings(
                        sensitive_apps=sensitive_apps,
                        profile_rules=ProfileRules.from_config(settings),
                    )
            except Exception:
                logger.exception("settings_injection_apply_failed")

            try:
                tray.notify("Настройки применены")
            except Exception as notify_exc:  # noqa: BLE001
                logger.debug("tray_notify_failed error=%s", type(notify_exc).__name__)

        def show_settings_window() -> None:
            """Один экземпляр: повторный запрос только поднимает окно."""
            nonlocal _wizard_window
            # Мастер и настройки не живут одновременно. Ни в коем случае не
            # вызываем on_wizard_close: это завершило бы приложение.
            if _wizard_window is not None:
                if window_alive(_wizard_window):
                    try:
                        _wizard_window.show()
                    except Exception as exc:  # noqa: BLE001 — окно мертво
                        logger.debug(
                            "wizard_show_failed error=%s", type(exc).__name__
                        )
                        _wizard_window = None
                    else:
                        logger.info("ui_conflict active=wizard requested=settings")
                        notify_conflict(t("tray.conflict.wizard_open"))
                        return
                else:
                    _wizard_window = None
            if settings_windows:
                window = settings_windows[0]
                try:
                    if window.window.winfo_exists():
                        window.show()
                        return
                except Exception as exc:  # noqa: BLE001 — окно уничтожено
                    logger.debug(
                        "settings_probe_failed error=%s", type(exc).__name__
                    )
                settings_windows.clear()
            try:
                window = open_settings_window(
                    root,
                    close_settings,
                    settings=settings,
                    on_saved=apply_saved_settings,
                )
            except Exception:  # noqa: BLE001 — трей должен жить без настроек
                logger.exception("settings_window_failed")
                try:
                    tray.notify("Не удалось открыть настройки")
                except Exception as notify_exc:  # noqa: BLE001
                    logger.debug(
                        "tray_notify_failed error=%s",
                        type(notify_exc).__name__,
                    )
                return
            settings_windows.append(window)
            sync_input_block()
            logger.info("settings_window_opened")

        def drain_ui() -> None:
            """Главный поток: разобрать ui_queue и снова встать в after(50)."""
            while True:
                try:
                    command = ui_queue.get_nowait()
                except queue.Empty:
                    break
                if isinstance(command, tuple) and command and command[0] == "indicator":
                    # Единственный поток, где разрешены Tk-вызовы индикатора.
                    if indicator is not None:
                        try:
                            indicator.set_state(command[1])
                        except Exception as exc:  # noqa: BLE001 — UI не роняет цикл
                            logger.warning(
                                "indicator_set_state_failed error=%s",
                                type(exc).__name__,
                            )
                    continue
                if command == "quit":
                    logger.info("ui_quit")
                    root.quit()
                    return
                if command == "settings":
                    show_settings_window()
                if command == "wizard":
                    show_wizard_window()
            try:
                root.after(UI_POLL_MS, drain_ui)
            except Exception as exc:  # noqa: BLE001 — root могли уничтожить
                logger.debug("ui_after_failed error=%s", type(exc).__name__)

        logger.info(
            "app_ready config_version=%s state=%s",
            settings.get("config_version"),
            controller.state.value,
        )
        # Трей всегда в своём потоке: только так можно проверить NIM_ADD и не
        # зависнуть невидимым, если иконку создать не удалось.
        tray.run_detached()
        if not tray.wait_ready(TRAY_READY_TIMEOUT_S):
            logger.error("tray_unavailable integrity=%s", process_integrity)
            if root is not None:
                show_tray_unavailable(root)
            return 1
        if root is None:
            # Без Tk главный поток ждёт «Выход» из трея вместо tray.run().
            wait_for_tray_exit(quit_event)
        else:
            # Tk-цикл и разбор ui_queue — в главном потоке.
            root.after(UI_POLL_MS, drain_ui)
            root.after(WIZARD_DELAY_MS, maybe_show_wizard)
            root.mainloop()
        logger.info("app_stopped")
        return 0
    finally:
        # Гарантированная очистка: мастер → watcher → хуки → контроллер →
        # микрофон → трей → Tk-root → мьютекс.
        if quit_listener is not None:
            try:
                quit_listener.stop()
            except Exception as exc:  # noqa: BLE001 — очистка best-effort
                logger.debug("quit_listener_cleanup_error error=%s", type(exc).__name__)
        if _wizard_window is not None:
            try:
                _wizard_window.destroy()
            except Exception as exc:
                logger.debug("wizard_cleanup_error error=%s", type(exc).__name__)
        if watcher is not None:
            try:
                watcher.stop()
            except Exception as exc:
                logger.debug("watcher_cleanup_error error=%s", exc)
        if watchdog is not None:
            try:
                watchdog.stop()
            except Exception as exc:
                logger.debug("watchdog_cleanup_error error=%s", exc)
        if hotkeys is not None:
            try:
                hotkeys.unregister_all()
            except Exception as exc:
                logger.debug("hotkeys_cleanup_error error=%s", exc)
        if controller is not None:
            try:
                controller.stop()
            except Exception as exc:
                logger.debug("controller_cleanup_error error=%s", exc)
        if audio is not None:
            try:
                audio.close()
            except Exception as exc:
                logger.debug("audio_cleanup_error error=%s", exc)
        if engine is not None:
            try:
                engine.close()
            except Exception as exc:
                logger.debug("engine_cleanup_error error=%s", exc)
        if tray is not None:
            try:
                tray.stop()
            except Exception as exc:
                logger.debug("tray_cleanup_error error=%s", type(exc).__name__)
        if indicator is not None:
            try:
                indicator.destroy()
            except Exception as exc:
                logger.debug("indicator_cleanup_error error=%s", type(exc).__name__)
        if root is not None:
            try:
                root.destroy()
            except Exception as exc:
                logger.debug("root_cleanup_error error=%s", type(exc).__name__)
        instance.release()
        shutdown_logging()


if __name__ == "__main__":
    raise SystemExit(main())
