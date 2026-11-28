"""Оркестратор вставки: профиль окна → хорда → Unicode-fallback.

Основной путь — буфер обмена + paste-хорда профиля (DEC-03, T-4.5): терминал
получает `ctrl+shift+v`, остальные — `ctrl+v`. Если хорда не ушла в окно,
текст вводится через `SendInput`/`KEYEVENTF_UNICODE`; буфер к тому моменту уже
возвращён. Проверка цели (смена окна, sensitive, elevated, не-текстовое окно)
остаётся ДО любой вставки и повторяется перед Unicode-вводом.

Текст и заголовки окон не логируются — только длина, профиль, режим и тип
ошибки.
"""
from __future__ import annotations

import logging
import os
import threading
from typing import Callable, Iterable, Optional

from core.errors import InjectionError
from inject.clipboard import Clipboard
from inject.input import (
    DEFAULT_PASTE_CHORD,
    failure_reason,
    is_paste_failure,
    send_paste,
    send_unicode as default_send_unicode,
)
from inject.profiles import DEFAULT, ProfileRules, normalize_profile
from inject.target import (
    TargetInfo,
    foreground_target,
    is_text_target,
    sensitive_exe,
)
from ui.strings import t

logger = logging.getLogger(__name__)

# Прежний буфер возвращаем с задержкой: целевое окно должно успеть вставить.
RESTORE_DELAY_S = 0.5

UNICODE_FAILED_USER_MESSAGE = (
    "Не удалось вставить текст — он скопирован в буфер обмена."
)

NO_LAST_RESULT = t("tray.no_last") + "."
UNDO_HOTKEY = "ctrl+z"
UNDO_SEND_FAILED = "Не удалось отменить вставку."


def _default_send_undo() -> None:
    """Нажать Ctrl+Z в активном окне; ошибка — `InjectionError`."""
    try:
        import keyboard
    except Exception as exc:  # noqa: BLE001
        raise InjectionError(
            detail=f"undo_keyboard_unavailable type={type(exc).__name__}",
            user_message=UNDO_SEND_FAILED,
        ) from exc
    try:
        keyboard.send(UNDO_HOTKEY)
    except Exception as exc:  # noqa: BLE001
        raise InjectionError(
            detail=f"undo_send_failed type={type(exc).__name__}",
            user_message=UNDO_SEND_FAILED,
        ) from exc


class Injector:
    """Скопировать текст, нажать хорду профиля; при сбое — Unicode-ввод."""

    def __init__(
        self,
        clipboard=None,
        send: Optional[Callable[[tuple[str, ...]], object]] = None,
        restore_delay_s: float = RESTORE_DELAY_S,
        timer_factory: Optional[Callable[..., object]] = None,
        target_provider: Optional[Callable[[], Optional[TargetInfo]]] = None,
        text_checker: Optional[Callable[[TargetInfo], bool]] = None,
        sensitive_checker: Optional[
            Callable[[Optional[str], Iterable[str]], bool]
        ] = None,
        sensitive_apps: Optional[Iterable[str]] = None,
        send_unicode: Optional[Callable[[str], object]] = None,
        profile_rules: Optional[ProfileRules] = None,
        notify: Optional[Callable[[str], None]] = None,
        send_undo: Optional[Callable[[], object]] = None,
    ) -> None:
        self._clipboard = clipboard if clipboard is not None else Clipboard()
        self._send = send if send is not None else send_paste
        self._send_unicode = (
            send_unicode if send_unicode is not None else default_send_unicode
        )
        self._rules = profile_rules if profile_rules is not None else ProfileRules()
        self._notify_cb = notify
        self._send_undo = send_undo if send_undo is not None else _default_send_undo
        self._restore_delay_s = float(restore_delay_s)
        self._timer_factory = (
            timer_factory if timer_factory is not None else threading.Timer
        )
        self._target_provider = target_provider or foreground_target
        self._text_checker = text_checker or is_text_target
        self._sensitive_checker = sensitive_checker or sensitive_exe
        self._sensitive_apps = tuple(sensitive_apps or ())
        self._target: Optional[TargetInfo] = None
        # T-4.6/T-4.10: единственная разрешённая ссылка на текст — до следующей
        # диктовки или явного clear_last(); в логи и события не попадает.
        self._last_text: Optional[str] = None
        self._last_target: Optional[TargetInfo] = None

    @property
    def target(self) -> Optional[TargetInfo]:
        return self._target

    @property
    def profile_rules(self) -> ProfileRules:
        return self._rules

    def apply_settings(
        self,
        *,
        sensitive_apps: Optional[Iterable[str]] = None,
        profile_rules: Optional[ProfileRules] = None,
    ) -> None:
        """Применить защищённые приложения и профили без перезапуска."""
        if sensitive_apps is not None:
            self._sensitive_apps = tuple(sensitive_apps)
        if profile_rules is not None:
            self._rules = profile_rules
        logger.info(
            "injector_settings_applied sensitive=%d profiles=%s overrides=%d",
            len(self._sensitive_apps),
            self._rules.enabled,
            len(self._rules.overrides),
        )

    @property
    def last_text(self) -> Optional[str]:
        """Текст последнего результата; живёт до следующей диктовки/выхода."""
        return self._last_text

    @property
    def last_target(self) -> Optional[TargetInfo]:
        return self._last_target

    @property
    def has_last_result(self) -> bool:
        return bool(self._last_text)

    def remember(self, text: str, target: Optional[TargetInfo] = None) -> None:
        """Запомнить текст последнего результата (успех или блокировка)."""
        if not isinstance(text, str) or not text:
            return
        self._last_text = text
        self._last_target = target if target is not None else self._target

    def clear_last(self) -> None:
        """Забыть последний результат (новая диктовка или выход)."""
        self._last_text = None
        self._last_target = None

    def copy_last(self) -> bool:
        """Скопировать последний результат; нет результата — notify, без сбоя."""
        text = self._last_text
        if not text:
            self._notify_user(NO_LAST_RESULT)
            logger.info("copy_last_empty")
            return False
        try:
            self._clipboard.copy(text)
        except InjectionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise InjectionError(
                detail=f"copy_last_failed type={type(exc).__name__}",
                user_message="Не удалось скопировать последний результат.",
            ) from exc
        logger.info("copy_last chars=%d", len(text))
        self._notify_user("Последний результат скопирован в буфер обмена.")
        return True

    def undo_last(self) -> bool:
        """Отменить последнюю вставку в том же окне; иначе — notify."""
        text = self._last_text
        if not text:
            self._notify_user(NO_LAST_RESULT)
            logger.info("undo_last_empty")
            return False
        current = self._current_target()
        denial = self._undo_denial(self._last_target, current)
        if denial is not None:
            reason, message = denial
            logger.info("undo_last_blocked reason=%s", reason)
            self._notify_user(message)
            return False
        try:
            self._send_undo()
        except InjectionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise InjectionError(
                detail=f"undo_send_failed type={type(exc).__name__}",
                user_message=UNDO_SEND_FAILED,
            ) from exc
        logger.info("undo_last chars=%d", len(text))
        self._notify_user("Вставка отменена.")
        return True

    def capture_target(self) -> Optional[TargetInfo]:
        """Запомнить активное окно на старте диктовки."""
        try:
            target = self._target_provider()
        except Exception as exc:  # noqa: BLE001 — не мешаем начать запись
            logger.warning(
                "injection_target_capture_failed error=%s", type(exc).__name__
            )
            target = None
        self._target = target
        if target is None:
            logger.info("injection_target_missing")
        else:
            logger.info(
                "injection_target_captured exe=%s class=%s elevated=%s profile=%s",
                os.path.basename(target.exe) if target.exe else "unknown",
                target.class_name or "unknown",
                target.elevated,
                self._profile(),
            )
        return target

    @property
    def restore_delay_s(self) -> float:
        return self._restore_delay_s

    def inject(self, text: str) -> bool:
        """Вставить текст. Пустой текст — ничего не делать; ошибка — исключение."""
        if not isinstance(text, str) or not text.strip():
            logger.debug("injection_skipped reason=empty_text")
            return False

        self.remember(text, self._target)
        self._blocked_or_raise(text)

        previous = None
        try:
            previous = self._clipboard.snapshot()
        except Exception as exc:  # noqa: BLE001 — снимок буфера best-effort
            logger.debug(
                "clipboard_snapshot_failed error=%s", type(exc).__name__
            )

        try:
            self._clipboard.copy(text)
        except InjectionError:
            self._restore(previous)
            raise
        except Exception as exc:  # noqa: BLE001 — буфер может падать как угодно
            self._restore(previous)
            raise InjectionError(
                detail=f"injection_failed type={type(exc).__name__}"
            ) from exc

        profile = self._profile()
        chord = self._paste_chord(profile)
        reason = self._paste(previous, chord)
        if reason is None:
            logger.info(
                "injection_pasted chars=%d profile=%s mode=clipboard",
                len(text),
                profile,
            )
            self._schedule_restore(previous)
            return True

        logger.info(
            "injection_paste_failed chars=%d profile=%s reason=%s",
            len(text),
            profile,
            reason,
        )
        # Окно могли сменить/закрыть, пока шла неудачная вставка.
        self._blocked_or_raise(text)
        self._restore(previous)

        try:
            self._send_unicode(text)
        except InjectionError as exc:
            self._copy_for_manual(text)
            raise InjectionError(
                detail=(
                    f"injection_unicode_failed paste={reason} "
                    f"error={failure_reason(exc.detail)}"
                ),
                user_message=UNICODE_FAILED_USER_MESSAGE,
            ) from exc
        except Exception as exc:  # noqa: BLE001
            self._copy_for_manual(text)
            raise InjectionError(
                detail=(
                    f"injection_unicode_failed paste={reason} "
                    f"error={type(exc).__name__}"
                ),
                user_message=UNICODE_FAILED_USER_MESSAGE,
            ) from exc

        logger.info(
            "injection_typed chars=%d profile=%s mode=unicode",
            len(text),
            profile,
        )
        return True

    # ------------------------------------------------------------------ #
    # Внутреннее
    # ------------------------------------------------------------------ #

    def _profile(self) -> str:
        """Профиль активного окна: правила по exe, иначе сохранённый в target."""
        target = self._target
        exe = target.exe if target is not None else None
        try:
            profile = self._rules.profile_for(exe or "")
        except Exception as exc:  # noqa: BLE001 — правила не должны ломать вставку
            logger.warning(
                "injection_profile_failed error=%s", type(exc).__name__
            )
            profile = DEFAULT
        if profile == DEFAULT and target is not None:
            try:
                stored = normalize_profile(target.profile)
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "injection_profile_stored_failed error=%s",
                    type(exc).__name__,
                )
                stored = DEFAULT
            if stored != DEFAULT:
                return stored
        return profile

    def _paste_chord(self, profile: str) -> tuple[str, ...]:
        """Хорда вставки профиля; при сбое правил — штатная `ctrl+v`."""
        target = self._target
        exe = target.exe if target is not None else None
        try:
            chord = self._rules.paste_chord(profile, exe)
        except Exception as exc:  # noqa: BLE001 — конфиг редактируемый
            logger.warning(
                "injection_chord_failed profile=%s error=%s",
                profile,
                type(exc).__name__,
            )
            chord = None
        return tuple(chord) if chord else DEFAULT_PASTE_CHORD

    def _paste(
        self, previous: Optional[object], chord: tuple[str, ...]
    ) -> Optional[str]:
        """Нажать хорду; None — сработало, иначе короткий код причины.

        Ошибка, которую нельзя классифицировать как «вставка не сработала»,
        пробрасывается сразу: Unicode-ввод не должен маскировать сбой.
        """
        try:
            result = self._send(chord)
        except InjectionError as exc:
            if not is_paste_failure(exc):
                self._restore(previous)
                raise
            return failure_reason(exc.detail)
        except Exception as exc:  # noqa: BLE001 — ввод может падать как угодно
            self._restore(previous)
            raise InjectionError(
                detail=f"injection_failed type={type(exc).__name__}"
            ) from exc
        if result is False:
            return "paste_not_sent"
        return None

    def _blocked_or_raise(self, text: str) -> None:
        """Почему вставлять нельзя; при отказе — копируем текст и бросаем.

        Текст при отказе остаётся в буфере: пользователь вставит вручную.
        Буфер не восстанавливаем, чтобы не потерять этот текст. Ни хорда,
        ни Unicode при отказе не отправляются.
        """
        denial = self._target_denial()
        if denial is None:
            return
        reason, user_message = denial
        try:
            self._clipboard.copy(text)
        except InjectionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise InjectionError(
                detail=f"injection_blocked_copy_failed type={type(exc).__name__}",
                user_message="Не удалось скопировать текст в буфер обмена.",
            ) from exc
        logger.info(
            "injection_blocked reason=%s profile=%s chars=%d",
            reason,
            self._profile(),
            len(text),
        )
        raise InjectionError(
            detail=f"injection_blocked reason={reason}",
            user_message=user_message,
        )

    def _copy_for_manual(self, text: str) -> None:
        """После двойного сбоя оставить текст в буфере для ручной вставки."""
        try:
            self._clipboard.copy(text)
        except Exception as exc:  # noqa: BLE001 — best-effort
            logger.warning(
                "clipboard_copy_after_failure_failed error=%s",
                type(exc).__name__,
            )

    def _target_denial(self) -> Optional[tuple[str, str]]:
        """Почему вставлять нельзя; None — можно."""
        captured = self._target
        try:
            current = self._target_provider()
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "injection_target_check_failed error=%s", type(exc).__name__
            )
            current = None

        if captured is None or current is None or current.hwnd != captured.hwnd:
            return ("window_changed", "Окно изменилось — текст скопирован")
        if self._sensitive_checker(captured.exe, self._sensitive_apps):
            return ("sensitive", "Защищённое окно — текст скопирован")
        if not self._text_checker(captured):
            return ("not_text", "Окно не принимает текст — текст скопирован")
        if captured.elevated:
            return (
                "elevated",
                "Окно запущено от администратора — текст скопирован",
            )
        return None

    def _current_target(self) -> Optional[TargetInfo]:
        """Активное окно на момент отмены; сбой — None (отмена запрещена)."""
        try:
            return self._target_provider()
        except Exception as exc:  # noqa: BLE001
            logger.debug("undo_target_failed error=%s", type(exc).__name__)
            return None

    def _undo_denial(
        self, target: Optional[TargetInfo], current: Optional[TargetInfo]
    ) -> Optional[tuple[str, str]]:
        """Почему отменять нельзя; None — можно (окно то же и безопасное)."""
        if target is None or current is None or current.hwnd != target.hwnd:
            return ("window_changed", "Окно изменилось — отмена недоступна")
        sensitive = self._sensitive_checker(
            current.exe, self._sensitive_apps
        ) or self._sensitive_checker(target.exe, self._sensitive_apps)
        if sensitive:
            return ("sensitive", "Защищённое окно — отмена недоступна")
        if current.elevated or target.elevated:
            return (
                "elevated",
                "Окно запущено от администратора — отмена недоступна",
            )
        if not self._text_checker(current):
            return ("not_text", "Окно не принимает текст — отмена недоступна")
        return None

    def _notify_user(self, message: str) -> None:
        """Уведомление в трей; сбой колбэка не ломает действие."""
        if self._notify_cb is None:
            return
        try:
            self._notify_cb(message)
        except Exception as exc:  # noqa: BLE001
            logger.debug("injection_notify_failed error=%s", type(exc).__name__)

    def _restore(self, previous: Optional[object]) -> None:
        if previous is None:
            return
        try:
            self._clipboard.restore(previous)
        except Exception as exc:  # noqa: BLE001 — восстановление best-effort
            logger.warning("clipboard_restore_failed error=%s", type(exc).__name__)

    def _schedule_restore(self, previous: Optional[object]) -> None:
        if previous is None:
            return
        timer = self._timer_factory(
            self._restore_delay_s, self._restore, (previous,)
        )
        try:
            timer.daemon = True
        except Exception:  # pragma: no cover — у тестового таймера может не быть
            pass
        timer.start()
