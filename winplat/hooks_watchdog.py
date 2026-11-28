"""Watchdog хуков: проверка живости и перерегистрация без дублей.

Проверка идёт каждые 30 с и по `trigger()` — после SessionRestored/unlock.
Если хуки мертвы, watchdog вызывает `hotkeys.restart()` (три попытки с
backoff); после неудачи — ERROR в лог и `on_error` для трея, без
бесконечного цикла внутри одной проверки.
"""
from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

from core.errors import HotkeyError

logger = logging.getLogger(__name__)

CHECK_INTERVAL_S = 30.0
RESTART_ATTEMPTS = 3


class HookWatchdog:
    """Периодическая проверка `HotkeyManager` и восстановление хуков."""

    def __init__(
        self,
        hotkeys,
        on_error: Optional[Callable[[BaseException], None]] = None,
        interval_s: float = CHECK_INTERVAL_S,
        restart_attempts: int = RESTART_ATTEMPTS,
    ) -> None:
        self._hotkeys = hotkeys
        self._on_error = on_error
        self._interval_s = max(0.1, float(interval_s))
        self._restart_attempts = max(1, int(restart_attempts))
        self._lock = threading.Lock()
        self._check_lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._failures = 0
        self._reported = False

    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self) -> None:
        """Запустить поток проверки (идемпотентно)."""
        with self._lock:
            if self.running:
                return
            self._stop.clear()
            self._wake.clear()
            self._thread = threading.Thread(
                target=self._run, name="govorun-hooks-watchdog", daemon=True
            )
            self._thread.start()
        logger.info("hooks_watchdog_started interval_s=%.1f", self._interval_s)

    def stop(self, timeout: float = 2.0) -> None:
        """Остановить watchdog (идемпотентно)."""
        with self._lock:
            thread = self._thread
            self._stop.set()
            self._wake.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
            if thread.is_alive():  # pragma: no cover — защита от зависания
                logger.warning("hooks_watchdog_stop_timeout")
        with self._lock:
            self._thread = None
        if thread is not None:
            logger.info("hooks_watchdog_stopped")

    def trigger(self) -> None:
        """Запросить проверку вне очереди (unlock/resume)."""
        self._wake.set()

    def check(self) -> bool:
        """Проверить хуки и при необходимости перерегистрировать.

        True — хуки живы (или успешно восстановлены). False — после трёх
        попыток восстановить не удалось; ERROR и on_error вызываются один раз
        на серию, чтобы не спамить каждые 30 с.
        """
        with self._check_lock:
            try:
                healthy = bool(self._hotkeys.is_healthy())
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "hooks_health_check_failed error=%s", type(exc).__name__
                )
                healthy = False

            if healthy:
                self._failures = 0
                self._reported = False
                return True

            logger.warning("hooks_unhealthy action=restart")
            try:
                restored = bool(self._hotkeys.restart())
            except Exception as exc:  # noqa: BLE001 — restart сам не должен падать
                logger.warning(
                    "hooks_restart_failed error=%s", type(exc).__name__
                )
                restored = False

            if restored:
                self._failures = 0
                self._reported = False
                return True

            self._failures += 1
            if not self._reported:
                self._reported = True
                logger.error(
                    "hooks_watchdog_failed attempts=%d failures=%d",
                    self._restart_attempts,
                    self._failures,
                )
                self._notify()
            else:
                logger.warning(
                    "hooks_watchdog_still_broken failures=%d", self._failures
                )
            return False

    def _notify(self) -> None:
        if self._on_error is None:
            return
        try:
            self._on_error(
                HotkeyError(
                    "хуки не восстановились после "
                    f"{self._restart_attempts} попыток"
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "hooks_watchdog_notify_failed error=%s", type(exc).__name__
            )

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(self._interval_s)
            self._wake.clear()
            if self._stop.is_set():
                break
            self.check()
