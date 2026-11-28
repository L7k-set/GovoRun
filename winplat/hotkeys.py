"""Горячие клавиши: один keyboard hook для записи плюс фиксированные действия.

Служебные действия (Esc, Ctrl+Alt+C, Ctrl+Alt+Q) остаются на `add_hotkey`
с прежним срабатыванием при отпускании. PTT/toggle идут через один
keyboard-хук и `GetAsyncKeyState`, чтобы точно проверять модификаторы.
"""
from __future__ import annotations

import ctypes
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from core.errors import HotkeyError
from core.events import Cancel, CopyLast, PttStart, PttStop, Quit, Toggle
from winplat import hotkey_spec as hs
from winplat.mouse import MouseHook

logger = logging.getLogger(__name__)

PostEvent = Callable[[Any], bool]
TOGGLE_GUARD_S = 0.25
WATCHDOG_INTERVAL_S = 0.15
_MOUSE_NAMES = tuple(hs.MOUSE_KEYS)


@dataclass(frozen=True)
class HotkeySpec:
    """Проверенная конфигурация хоткеев."""

    push_to_talk: str
    toggle: str | None
    cancel: str
    copy_last: str
    quit: str
    hold_ms: int
    push_to_talk_alt: str | None = None


def parse_hotkey_spec(config: dict | Any) -> HotkeySpec:
    """Проверить полный конфиг/секцию hotkeys; ошибка — HotkeyError."""
    get = config.get if hasattr(config, "get") else lambda key, default=None: default
    values: dict[str, str | None] = {}
    for role in hs.ROLES:
        raw = get(role, hs.DEFAULTS[role])
        normalized, error = hs.validate(role, raw)
        if error is not None:
            raise HotkeyError(
                detail=f"hotkeys.{role}: {error}",
                user_message=error,
            )
        values[role] = normalized
    for first, second in (
        ("push_to_talk", "push_to_talk_alt"),
        ("push_to_talk", "toggle"),
        ("push_to_talk_alt", "toggle"),
    ):
        if hs.conflicts(values[first], values[second]):
            raise HotkeyError(
                detail=f"hotkeys conflict: {first} / {second}",
                user_message="Привязки удержания и переключения не должны совпадать.",
            )
    try:
        hold_ms = int(get("push_to_talk_hold_ms", 150))
    except (TypeError, ValueError) as exc:
        raise HotkeyError("Некорректное удержание push-to-talk.") from exc
    if not 0 <= hold_ms <= 2000:
        raise HotkeyError("Удержание push-to-talk должно быть 0..2000 мс.")
    return HotkeySpec(
        push_to_talk=values["push_to_talk"] or "f9",
        toggle=values["toggle"],
        cancel=values["cancel"] or "esc",
        copy_last=values["copy_last"] or "ctrl+alt+c",
        quit=values["quit"] or "ctrl+alt+q",
        hold_ms=hold_ms,
        push_to_talk_alt=values["push_to_talk_alt"],
    )


class _PttDebouncer:
    """Удержание PTT с задержкой и защитой от автоповтора."""

    def __init__(
        self,
        post_event: PostEvent,
        hold_ms: int,
        timer_factory: Callable = threading.Timer,
    ) -> None:
        self._post = post_event
        self._hold_s = hold_ms / 1000.0
        self._timer_factory = timer_factory
        self._lock = threading.Lock()
        self._held = False
        self._started = False
        self._timer: Any = None

    def press(self) -> None:
        with self._lock:
            if self._held:
                return
            self._held = True
            self._started = False
            timer = self._timer_factory(self._hold_s, self._on_hold)
            self._timer = timer
            timer.start()

    def _on_hold(self) -> None:
        with self._lock:
            if not self._held or self._started:
                return
            self._started = True
        self._post(PttStart())

    def release(self) -> None:
        with self._lock:
            if not self._held:
                return
            self._held = False
            timer = self._timer
            self._timer = None
            started = self._started
            self._started = False
        if timer is not None:
            timer.cancel()
        if started:
            self._post(PttStop())

    def cancel(self) -> None:
        """Сбросить состояние без публикации PttStop."""
        with self._lock:
            self._held = False
            self._started = False
            timer = self._timer
            self._timer = None
        if timer is not None:
            timer.cancel()


@dataclass(frozen=True)
class _Source:
    role: str
    text: str
    key: str | None
    mouse: str | None
    modifiers: frozenset[str]


_VK_CODES: dict[str, tuple[int, ...]] = {
    "backspace": (0x08,),
    "tab": (0x09,),
    "enter": (0x0D,),
    "shift": (0xA0, 0xA1),
    "ctrl": (0xA2, 0xA3),
    "alt": (0xA4, 0xA5),
    "esc": (0x1B,),
    "space": (0x20,),
    "pageup": (0x21,),
    "pagedown": (0x22,),
    "end": (0x23,),
    "home": (0x24,),
    "left": (0x25,),
    "up": (0x26,),
    "right": (0x27,),
    "down": (0x28,),
    "insert": (0x2D,),
    "delete": (0x2E,),
    "win": (0x5B, 0x5C),
    "mouse_middle": (0x04,),
    "mouse_x1": (0x05,),
    "mouse_x2": (0x06,),
}
for _index in range(1, 25):
    _VK_CODES[f"f{_index}"] = (0x6F + _index,)
for _char in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789":
    _VK_CODES[_char.casefold()] = (ord(_char),)

# Scan codes Set 1: физическая клавиша, не зависит от русской/английской
# раскладки. Это важно и для захвата, и для runtime.
_SCAN_CODE_KEYS: dict[int, str] = {
    0x01: "esc",
    0x02: "1",
    0x03: "2",
    0x04: "3",
    0x05: "4",
    0x06: "5",
    0x07: "6",
    0x08: "7",
    0x09: "8",
    0x0A: "9",
    0x0B: "0",
    0x0E: "backspace",
    0x0F: "tab",
    0x10: "q",
    0x11: "w",
    0x12: "e",
    0x13: "r",
    0x14: "t",
    0x15: "y",
    0x16: "u",
    0x17: "i",
    0x18: "o",
    0x19: "p",
    0x1C: "enter",
    0x1D: "ctrl",
    0x1E: "a",
    0x1F: "s",
    0x20: "d",
    0x21: "f",
    0x22: "g",
    0x23: "h",
    0x24: "j",
    0x25: "k",
    0x26: "l",
    0x2A: "shift",
    0x2C: "z",
    0x2D: "x",
    0x2E: "c",
    0x2F: "v",
    0x30: "b",
    0x31: "n",
    0x32: "m",
    0x36: "shift",
    0x38: "alt",
    0x39: "space",
    0x3B: "f1",
    0x3C: "f2",
    0x3D: "f3",
    0x3E: "f4",
    0x3F: "f5",
    0x40: "f6",
    0x41: "f7",
    0x42: "f8",
    0x43: "f9",
    0x44: "f10",
    0x47: "home",
    0x48: "up",
    0x49: "pageup",
    0x4B: "left",
    0x4D: "right",
    0x4F: "end",
    0x50: "down",
    0x51: "pagedown",
    0x52: "insert",
    0x53: "delete",
    0x57: "f11",
    0x58: "f12",
    0x5B: "win",
    0x5C: "win",
}
for _index in range(13, 25):
    _SCAN_CODE_KEYS[0x64 + (_index - 13)] = f"f{_index}"


def _default_key_pressed(name: str) -> bool:
    if not hasattr(ctypes, "windll"):
        return False
    codes = _VK_CODES.get(name)
    if not codes:
        return False
    try:
        user32 = ctypes.windll.user32
        return any(bool(user32.GetAsyncKeyState(code) & 0x8000) for code in codes)
    except Exception:  # noqa: BLE001 — WinAPI недоступен
        return False


def _event_key(event: Any) -> str | None:
    try:
        scan_code = int(getattr(event, "scan_code", 0) or 0)
    except (TypeError, ValueError):
        scan_code = 0
    scanned = _SCAN_CODE_KEYS.get(scan_code)
    if scanned is not None:
        return scanned
    raw = str(getattr(event, "name", "") or "").strip().casefold()
    if not raw:
        return None
    if raw.startswith("left ") or raw.startswith("right "):
        raw = raw.split(" ", 1)[1]
    raw = hs.ALIASES.get(raw, raw)
    if raw in {"ctrl", "alt", "shift", "win"}:
        return raw
    if raw in hs.KEY_NAMES:
        return raw
    return None


def _event_is_down(event: Any) -> bool | None:
    value = str(getattr(event, "event_type", "") or "").casefold()
    if value in {"down", "key down"}:
        return True
    if value in {"up", "key up"}:
        return False
    return None


class HotkeyManager:
    """Регистрация записи и служебных действий."""

    def __init__(
        self,
        keyboard_module=None,
        mouse_factory=None,
        timer_factory=None,
        clock: Callable[[], float] | None = None,
        key_state: Callable[[str], bool] | None = None,
        watchdog_interval_s: float = WATCHDOG_INTERVAL_S,
    ) -> None:
        self._kb = keyboard_module
        self._mouse_factory = mouse_factory or MouseHook
        self._timer_factory = timer_factory or threading.Timer
        self._clock = clock or time.monotonic
        self._key_state = key_state or _default_key_pressed
        self._watch_interval = max(0.02, float(watchdog_interval_s))
        self._post: PostEvent | None = None
        self._spec: HotkeySpec | None = None
        self._keyboard_handlers: list[Any] = []
        self._mouse_hook: MouseHook | None = None
        self._ptt: _PttDebouncer | None = None
        self._ptt_sources: tuple[_Source, ...] = ()
        self._toggle_source: _Source | None = None
        self._active_sources: dict[str, _Source] = {}
        self._toggle_keys: set[str] = set()
        self._last_toggle_at: float | None = None
        self._last_config: Any = None
        self._last_post: PostEvent | None = None
        self._observer: Callable[[Any], None] | None = None
        self._test_lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._watchdog_stop = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        self.dropped_toggle = 0

    def _emit(self, event: Any) -> bool:
        observer = self._observer
        if observer is not None:
            try:
                observer(event)
            except Exception:  # noqa: BLE001
                logger.debug("hotkey_observer_failed")
        if self._post is None:
            return False
        return self._post(event)

    def _post_toggle(self) -> None:
        now = self._clock()
        if self._last_toggle_at is not None and now - self._last_toggle_at < TOGGLE_GUARD_S:
            self.dropped_toggle += 1
            logger.debug("toggle_duplicate_ignored dropped=%d", self.dropped_toggle)
            return
        self._last_toggle_at = now
        self._emit(Toggle())

    @property
    def keyboard_handlers(self) -> list[Any]:
        return list(self._keyboard_handlers)

    @property
    def mouse_hook(self) -> MouseHook | None:
        return self._mouse_hook

    def _mods_down(self) -> frozenset[str]:
        return frozenset(
            modifier
            for modifier in ("ctrl", "alt", "shift")
            if self._key_state(modifier)
        )

    def _exact_modifiers(self, modifiers: frozenset[str]) -> bool:
        if self._key_state("win"):
            return False
        return self._mods_down() == modifiers

    def _source_held(self, source: _Source) -> bool:
        if source.mouse is not None:
            return bool(self._key_state(source.mouse))
        if source.key is None or not self._key_state(source.key):
            return False
        return all(self._key_state(modifier) for modifier in source.modifiers)

    def _add_source(self, source: _Source) -> None:
        with self._state_lock:
            if source.text in self._active_sources:
                return
            self._active_sources[source.text] = source
            if len(self._active_sources) == 1 and self._ptt is not None:
                self._ptt.press()

    def _remove_source(self, text: str) -> None:
        with self._state_lock:
            if text not in self._active_sources:
                return
            del self._active_sources[text]
            if not self._active_sources and self._ptt is not None:
                self._ptt.release()

    def _on_keyboard_event(self, event: Any) -> None:
        try:
            key = _event_key(event)
            down = _event_is_down(event)
            if key is None or down is None:
                return
            if key in ("ctrl", "alt", "shift"):
                if not down:
                    self._release_required_modifier(key)
                return
            if down:
                self._on_key_down(key)
            else:
                self._on_key_up(key)
        except Exception as exc:  # noqa: BLE001 — хук не должен падать
            logger.debug("hotkey_keyboard_event_failed error=%s", type(exc).__name__)

    def _on_key_down(self, key: str) -> None:
        if self._ptt is None:
            return
        with self._state_lock:
            for source in self._ptt_sources:
                if (
                    source.key == key
                    and source.text not in self._active_sources
                    and self._exact_modifiers(source.modifiers)
                ):
                    self._add_source(source)
            toggle = self._toggle_source
            if (
                toggle is not None
                and toggle.key == key
                and key not in self._toggle_keys
                and self._exact_modifiers(toggle.modifiers)
            ):
                self._toggle_keys.add(key)
                self._post_toggle()

    def _on_key_up(self, key: str) -> None:
        with self._state_lock:
            self._toggle_keys.discard(key)
            for source in list(self._active_sources.values()):
                if source.key == key or key in source.modifiers:
                    self._remove_source(source.text)

    def _release_required_modifier(self, modifier: str) -> None:
        with self._state_lock:
            for source in list(self._active_sources.values()):
                if modifier in source.modifiers:
                    self._remove_source(source.text)

    def _on_mouse_button(self, button: str, pressed: bool) -> None:
        try:
            with self._state_lock:
                if self._ptt is None:
                    return
                if pressed:
                    for source in self._ptt_sources:
                        if source.mouse == button:
                            self._add_source(source)
                    toggle = self._toggle_source
                    if toggle is not None and toggle.mouse == button:
                        self._post_toggle()
                else:
                    for source in list(self._active_sources.values()):
                        if source.mouse == button:
                            self._remove_source(source.text)
        except Exception as exc:  # noqa: BLE001
            logger.debug("hotkey_mouse_event_failed error=%s", type(exc).__name__)

    def _watchdog_loop(self) -> None:
        while not self._watchdog_stop.wait(self._watch_interval):
            try:
                self._watchdog_check()
            except Exception as exc:  # noqa: BLE001
                logger.debug("hotkey_watchdog_failed error=%s", type(exc).__name__)

    def _watchdog_check(self) -> None:
        with self._state_lock:
            for source in list(self._active_sources.values()):
                if not self._source_held(source):
                    logger.info("ptt_released_by_watchdog role=%s", source.role)
                    self._remove_source(source.text)

    def register(self, config: dict | Any, post_event: PostEvent) -> None:
        with self._lifecycle_lock:
            self._register_unlocked(config, post_event)

    def _register_unlocked(self, config: dict | Any, post_event: PostEvent) -> None:
        hotkeys_cfg = config.get("hotkeys", config) if hasattr(config, "get") else config
        spec = parse_hotkey_spec(hotkeys_cfg)
        kb = self._kb
        if kb is None:
            import keyboard as kb  # type: ignore[assignment]

        new_keyboard: list[Any] = []
        new_mouse: MouseHook | None = None
        new_ptt = _PttDebouncer(self._emit, spec.hold_ms, self._timer_factory)
        ptt_sources: list[_Source] = []
        for role in ("push_to_talk", "push_to_talk_alt"):
            value = getattr(spec, role)
            if value is None:
                continue
            binding = hs.parse(value)
            ptt_sources.append(
                _Source(
                    role=role,
                    text=binding.text,
                    key=binding.key,
                    mouse=binding.mouse,
                    modifiers=binding.modifiers,
                )
            )
        toggle_binding = hs.parse(spec.toggle) if spec.toggle is not None else None
        toggle_source = (
            _Source(
                role="toggle",
                text=toggle_binding.text,
                key=toggle_binding.key,
                mouse=toggle_binding.mouse,
                modifiers=toggle_binding.modifiers,
            )
            if toggle_binding is not None
            else None
        )

        try:
            hook = getattr(kb, "hook", None)
            if not callable(hook):
                raise HotkeyError("keyboard.hook недоступен.")
            new_keyboard.append(hook(self._on_keyboard_event, suppress=False))
            new_keyboard.extend(
                (
                    kb.add_hotkey(
                        spec.cancel,
                        lambda: self._emit(Cancel()),
                        suppress=False,
                        trigger_on_release=True,
                        timeout=0,
                    ),
                    kb.add_hotkey(
                        spec.copy_last,
                        lambda: self._emit(CopyLast()),
                        suppress=False,
                        trigger_on_release=True,
                        timeout=0,
                    ),
                    kb.add_hotkey(
                        spec.quit,
                        lambda: self._emit(Quit()),
                        suppress=False,
                        trigger_on_release=True,
                        timeout=0,
                    ),
                )
            )

            has_mouse = any(source.mouse is not None for source in ptt_sources) or (
                toggle_source is not None and toggle_source.mouse is not None
            )
            if has_mouse:
                new_mouse = self._mouse_factory(self._on_mouse_button)
                new_mouse.start()
        except Exception as exc:  # noqa: BLE001
            for handler in reversed(new_keyboard):
                try:
                    kb.unhook(handler)
                except Exception:  # pragma: no cover
                    pass
            if new_mouse is not None:
                try:
                    new_mouse.stop()
                except Exception:  # pragma: no cover
                    pass
            new_ptt.cancel()
            raise HotkeyError(f"не удалось зарегистрировать хоткеи: {exc}") from exc

        self.unregister_all()
        self._kb = kb
        self._post = post_event
        self._spec = spec
        self._ptt = new_ptt
        self._ptt_sources = tuple(ptt_sources)
        self._toggle_source = toggle_source
        self._active_sources = {}
        self._toggle_keys = set()
        self._keyboard_handlers = new_keyboard
        self._mouse_hook = new_mouse
        self._last_config = config
        self._last_post = post_event
        self._watchdog_stop = threading.Event()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop,
            name="govorun-hotkey-watchdog",
            daemon=True,
        )
        self._watchdog_thread.start()
        logger.info(
            "hotkeys_registered ptt=%s toggle=%s mouse_hook=%s",
            spec.push_to_talk,
            spec.toggle,
            new_mouse is not None,
        )

    def is_healthy(self) -> bool:
        with self._lifecycle_lock:
            return self._is_healthy_unlocked()

    def _is_healthy_unlocked(self) -> bool:
        spec = self._spec
        if spec is None or self._post is None:
            return False
        if len(self._keyboard_handlers) != self._expected_keyboard_handlers(spec):
            return False
        if not self._keyboard_listener_alive():
            return False
        has_mouse = any(
            source.mouse is not None
            for source in (*self._ptt_sources, self._toggle_source)
            if source is not None
        )
        if has_mouse and not self._mouse_hook_healthy():
            return False
        return True

    @staticmethod
    def _expected_keyboard_handlers(spec: HotkeySpec) -> int:
        # один keyboard hook + cancel + copy_last + quit
        return 4

    def _keyboard_listener_alive(self) -> bool:
        kb = self._kb
        if kb is None:
            return False
        listener = getattr(kb, "_listener", None)
        if listener is None:
            return bool(self._keyboard_handlers)
        if not getattr(listener, "listening", False):
            return False
        for name in ("listening_thread", "processing_thread"):
            thread = getattr(listener, name, None)
            if thread is not None and not thread.is_alive():
                return False
        return True

    def _mouse_hook_healthy(self) -> bool:
        mouse = self._mouse_hook
        if mouse is None:
            return False
        healthy = getattr(mouse, "is_healthy", None)
        if healthy is not None:
            try:
                return bool(healthy() if callable(healthy) else healthy)
            except Exception:  # noqa: BLE001
                return False
        if not getattr(mouse, "is_running", False):
            return False
        return getattr(mouse, "handle", None) is not None

    def restart(
        self,
        attempts: int = 3,
        backoff_s: tuple[float, ...] = (0.5, 1.0, 2.0, 5.0),
        sleep: Callable[[float], None] | None = None,
    ) -> bool:
        with self._lifecycle_lock:
            return self._restart_unlocked(attempts, backoff_s, sleep)

    def _restart_unlocked(
        self,
        attempts: int = 3,
        backoff_s: tuple[float, ...] = (0.5, 1.0, 2.0, 5.0),
        sleep: Callable[[float], None] | None = None,
    ) -> bool:
        if self._last_config is None or self._last_post is None:
            logger.warning("hooks_restart_no_config")
            return False
        sleeper = sleep or time.sleep
        attempts = max(1, int(attempts))
        for attempt in range(1, attempts + 1):
            if attempt > 1:
                delay = backoff_s[min(attempt - 2, len(backoff_s) - 1)]
                sleeper(delay)
            try:
                self.unregister_all()
                self.register(self._last_config, self._last_post)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "hooks_restart_failed attempt=%d error=%s",
                    attempt,
                    type(exc).__name__,
                )
                continue
            if self.is_healthy():
                logger.info("hooks_restarted attempt=%d", attempt)
                return True
            logger.warning("hooks_restart_unhealthy attempt=%d", attempt)
        return False

    def self_test(
        self,
        prompt: Callable[[], None] | None = None,
        timeout_s: float = 5.0,
    ) -> bool:
        received = threading.Event()

        def observer(event: Any) -> None:
            if isinstance(event, (PttStart, PttStop, Toggle, Cancel)):
                received.set()

        with self._test_lock:
            previous = self._observer
            self._observer = observer
            try:
                if prompt is not None:
                    try:
                        prompt()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "hotkey_self_test_prompt_failed error=%s",
                            type(exc).__name__,
                        )
                ok = received.wait(max(0.0, float(timeout_s)))
            finally:
                self._observer = previous
        logger.info("hotkey_self_test result=%s", "ok" if ok else "timeout")
        return bool(ok)

    def unregister_all(self) -> None:
        with self._lifecycle_lock:
            self._unregister_all_unlocked()

    def _unregister_all_unlocked(self) -> None:
        stop = getattr(self, "_watchdog_stop", None)
        if stop is not None:
            stop.set()
        thread = getattr(self, "_watchdog_thread", None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        self._watchdog_thread = None
        for handler in reversed(self._keyboard_handlers):
            try:
                if self._kb is not None:
                    self._kb.unhook(handler)
            except Exception as exc:  # pragma: no cover
                logger.debug("hotkey_unhook_error error=%s", exc)
        self._keyboard_handlers = []
        if self._mouse_hook is not None:
            try:
                self._mouse_hook.stop()
            except Exception as exc:  # pragma: no cover
                logger.debug("mouse_hook_stop_error error=%s", exc)
            self._mouse_hook = None
        with self._state_lock:
            self._active_sources.clear()
            self._toggle_keys.clear()
        if self._ptt is not None:
            self._ptt.cancel()
            self._ptt = None
        self._ptt_sources = ()
        self._toggle_source = None
        self._post = None
        self._spec = None
        self._last_toggle_at = None

    def cancel_ptt(self) -> None:
        """Сбросить удержание PTT без публикации PttStop."""
        with self._state_lock:
            self._active_sources.clear()
            self._toggle_keys.clear()
            if self._ptt is not None:
                self._ptt.cancel()

    def reset_state(self) -> None:
        """Сбросить удержание при lock/sleep/restart."""
        self.cancel_ptt()
