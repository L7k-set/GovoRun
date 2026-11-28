"""Контроллер состояний GovoRun: очередь событий и отдельный поток обработки.

Поток хука только публикует события. Вся работа с микрофоном, звуками и
состоянием идёт здесь. Если движок STT передан, после FINALIZING запись
обрезается по тишине, распознаётся и отдаётся в `on_text`; после удачной
вставки текст дополнительно уходит в `on_injected` (opt-in история). В
`SessionFinished` уходят только метрики, сам текст ни в события, ни в лог
не попадает.

Гигиена памяти (T-4.10): после распознавания сырой PCM обнуляется, локальные
ссылки на аудио/текст отпускаются и запускается `gc.collect()`. Текст не
сохраняется в атрибутах контроллера и не логируется; Python-строки
иммутабельны, поэтому их затирание — best-effort (см. `core.memory`).
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Optional

from audio.segmentation import join_transcripts, split_for_model
from audio.vad import trim_silence
from core.errors import MutedMicError
from core.events import (
    Cancel,
    CopyLast,
    Event,
    PttStart,
    PttStop,
    Quit,
    SessionAbort,
    SessionFinished,
    SessionRestored,
    Shutdown,
    Toggle,
    UndoLast,
)
from core.memory import drop_and_collect, wipe_array, wipe_text

logger = logging.getLogger(__name__)

# Срез ожидания первого аудиоблока: с ним SessionAbort прерывает ARMING
# за 0.05 с, а не ждёт весь first_block_timeout (1 с).
ABORT_SLICE_S = 0.05

# Короче этого порога после trim_silence распознавать нечего.
MIN_SPEECH_SECONDS = 0.2

# Столько секунд полной тишины считаем молчащим микрофоном, а не пустой сессией.
MUTED_MIN_SECONDS = 2.5


@dataclass(frozen=True)
class _Processed:
    """Нормализованный результат постобработки: текст и флаг отмены.

    Локальный тип: `core` не импортирует `postprocess`, общение по полям
    `text`/`cancelled` (duck typing).
    """

    text: str
    cancelled: bool = False


class AppState(str, Enum):
    """Состояния диктовки."""

    IDLE = "IDLE"
    ARMING = "ARMING"
    RECORDING = "RECORDING"
    FINALIZING = "FINALIZING"
    TRANSCRIBING = "TRANSCRIBING"
    INJECTING = "INJECTING"
    ERROR = "ERROR"


class Controller:
    """Конечный автомат с очередью событий и выделенным потоком."""

    def __init__(
        self,
        audio=None,
        sounds=None,
        engine=None,
        injector=None,
        on_state: Optional[Callable[[AppState], None]] = None,
        on_event: Optional[Callable[[Event], None]] = None,
        on_text: Optional[Callable[[str], None]] = None,
        on_injected: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[BaseException], None]] = None,
        postprocess: Optional[Callable[[str], object]] = None,
        max_events: int = 32,
        first_block_timeout: float = 1.0,
        max_record_seconds: int = 120,
        max_chunk_seconds: int = 24,
        unload_after_minutes: int = 0,
        detect_muted_mic: bool = True,
        sample_rate: int = 16000,
    ) -> None:
        self._audio = audio
        self._sounds = sounds
        self._engine = engine
        self._injector = injector
        self._on_state = on_state
        self._on_event = on_event
        self._on_text = on_text
        self._on_injected = on_injected
        self._on_error = on_error
        self._postprocess = postprocess
        self._first_block_timeout = first_block_timeout
        self._max_record_seconds = max_record_seconds
        self._max_chunk_seconds = max(1, int(max_chunk_seconds or 24))
        self._unload_after_s = max(0, int(unload_after_minutes or 0)) * 60
        self._detect_muted_mic = bool(detect_muted_mic)
        self._sample_rate = sample_rate

        self._state = AppState.IDLE
        self._events: queue.Queue[Event] = queue.Queue(maxsize=max_events)
        self._state_lock = threading.Lock()
        self._event_lock = threading.Lock()
        self._busy = False
        self._stop = threading.Event()
        self._abort_event = threading.Event()
        self._abort_reason: str | None = None
        self._input_blocked = False
        self._thread: threading.Thread | None = None
        self._session_start = 0.0
        self.dropped_events = 0

    # ------------------------------------------------------------------ #
    # Публичный API
    # ------------------------------------------------------------------ #

    @property
    def state(self) -> AppState:
        with self._state_lock:
            return self._state

    @property
    def busy(self) -> bool:
        return self._busy

    def set_state(self, state: AppState) -> None:
        with self._state_lock:
            previous = self._state
            self._state = state
        if previous is not state:
            logger.debug("state_changed old=%s new=%s", previous.value, state.value)
            if self._on_state is not None:
                self._on_state(state)

    def apply_settings(
        self,
        *,
        postprocess: Optional[Callable[[str], object]] = None,
        max_chunk_seconds: int | None = None,
        unload_after_minutes: int | None = None,
        detect_muted_mic: bool | None = None,
    ) -> None:
        """Применить настройки обработки на лету (без перезапуска)."""
        if postprocess is not None:
            self._postprocess = postprocess
        if max_chunk_seconds is not None:
            self._max_chunk_seconds = max(1, int(max_chunk_seconds or 24))
        if unload_after_minutes is not None:
            self._unload_after_s = max(0, int(unload_after_minutes or 0)) * 60
        if detect_muted_mic is not None:
            self._detect_muted_mic = bool(detect_muted_mic)
        logger.info(
            "controller_settings_applied chunk_s=%d unload_s=%d muted_detect=%s",
            self._max_chunk_seconds,
            self._unload_after_s,
            self._detect_muted_mic,
        )

    def set_input_blocked(self, blocked: bool) -> None:
        """Заглушить PTT/Toggle/действия, пока открыты настройки или мастер.

        Активная сессия прерывается, а не продолжает писать в скрытом режиме.
        """
        self._input_blocked = bool(blocked)
        if self._input_blocked and self.state not in (AppState.IDLE, AppState.ERROR):
            self.post(SessionAbort("ui_blocked"))
        elif not self._input_blocked and self._abort_reason == "ui_blocked":
            # UI-блокировка не должна оставлять latch, который снимается
            # только системным SessionRestored.
            self._abort_event.clear()
            self._abort_reason = None
            logger.info("controller_input_unblocked")
        logger.info("controller_input_blocked=%s", self._input_blocked)

    @property
    def input_blocked(self) -> bool:
        return self._input_blocked

    def post(self, event: Event) -> bool:
        """Неблокирующая публикация. При переполнении дропаем СТАРЫЕ события.

        Пока открыты настройки/мастер, пользовательские input-события не
        принимаются; системные abort/shutdown/restore проходят всегда.

        SessionAbort/Shutdown взводят `abort_event` ДО постановки в очередь:
        ожидание первого аудиоблока (срезы по 0.05 с) видит прерывание сразу,
        не дожидаясь разбора очереди.
        """
        if self._input_blocked and isinstance(
            event, (PttStart, PttStop, Toggle, Cancel, CopyLast, UndoLast)
        ):
            logger.debug("controller_input_ignored blocked=%s", type(event).__name__)
            return False
        if isinstance(event, (SessionAbort, Shutdown)):
            self._abort_event.set()
            if isinstance(event, SessionAbort):
                self._abort_reason = event.reason
            else:
                self._abort_reason = "shutdown"
        with self._event_lock:
            while self._events.full():
                try:
                    self._events.get_nowait()
                except queue.Empty:
                    break
                self.dropped_events += 1
                logger.warning("event_queue_full dropped=%d", self.dropped_events)
            self._events.put_nowait(event)
        return True

    def start(self) -> None:
        """Запустить поток контроллера (идемпотентно)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="govorun-controller", daemon=True
        )
        self._thread.start()
        logger.debug("controller_started")

    def stop(self, timeout: float = 2.0) -> None:
        """Остановить поток; в любом случае закрыть микрофон и снять busy."""
        self.post(Quit())
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
            if thread.is_alive():  # pragma: no cover — защита от зависшего audio.stop
                logger.warning("controller_stop_timeout")
        self._final_cleanup()
        self._clear_last()
        logger.debug("controller_stopped state=%s", self.state.value)

    def reset(self) -> None:
        """Гарантированный сброс статуса при завершении сессии."""
        self.set_state(AppState.IDLE)
        self._busy = False

    # ------------------------------------------------------------------ #
    # Внутреннее
    # ------------------------------------------------------------------ #

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    event = self._events.get(timeout=0.05)
                except queue.Empty:
                    self._check_auto_stop()
                    self._check_idle_unload()
                    continue
                if isinstance(event, Quit):
                    break
                try:
                    self._dispatch(event)
                except Exception as exc:  # pragma: no cover — не роняем поток
                    logger.exception("controller_event_failed type=%s", type(exc).__name__)
                    self._sounds_error()
                    self.set_state(AppState.ERROR)
                    self._final_cleanup()
                    self.set_state(AppState.IDLE)
                self._check_auto_stop()
                self._check_idle_unload()
        finally:
            self._final_cleanup()
            self._clear_last()
            self.set_state(AppState.IDLE)

    def _dispatch(self, event: Event) -> None:
        if isinstance(event, PttStart):
            self._start_session()
        elif isinstance(event, PttStop):
            self._stop_session()
        elif isinstance(event, Toggle):
            if self.state in (AppState.IDLE, AppState.ERROR):
                self._start_session()
            else:
                self._stop_session()
        elif isinstance(event, Cancel):
            self._cancel_session()
        elif isinstance(event, CopyLast):
            self._run_last_action("copy_last")
        elif isinstance(event, UndoLast):
            self._run_last_action("undo_last")
        elif isinstance(event, SessionAbort):
            self._abort_session(event.reason)
        elif isinstance(event, SessionRestored):
            self._restore_session()
        elif isinstance(event, Shutdown):
            self._shutdown_session(event.reason)

    def _start_session(self) -> None:
        if self.state not in (AppState.IDLE, AppState.ERROR) or self._audio is None:
            return
        if self._abort_event.is_set():
            # Сессия сейчас недоступна (lock/sleep/RDP/secure desktop):
            # микрофон не открываем вообще.
            logger.debug("session_start_suppressed reason=abort_pending")
            return
        self._clear_last()
        self._capture_injection_target()
        self._busy = True
        self._session_start = time.monotonic()
        self.set_state(AppState.ARMING)
        try:
            self._audio.open()
            self._audio.start()
            first_block = getattr(self._audio, "first_block", None)
            ready = False
            if first_block is not None:
                ready = self._wait_first_block(first_block)
            if not ready:
                if self._abort_event.is_set():
                    # Прерывание во время ARMING: буфер выбрасывается, IDLE.
                    # SessionFinished не публикуется; причину пишет _abort_session.
                    logger.info("arming_aborted")
                else:
                    logger.warning("first_block_timeout")
                    self._sounds_error()
                self._final_cleanup()
                self.set_state(AppState.IDLE)
                return
            self.set_state(AppState.RECORDING)
            # INFO-маркер для живой обратной связи в вотчере лога:
            # появляется в момент старта звука, до ожидания PttStop.
            logger.info("recording_started state=%s", AppState.RECORDING.value)
            self._sounds_start()
        except Exception as exc:
            logger.exception("audio_open_failed detail=%s", type(exc).__name__)
            self._sounds_error()
            self.set_state(AppState.ERROR)
            self._notify_error(exc)
            self._final_cleanup()
            # ERROR — промежуточное состояние для трея/лога, затем гарантированный IDLE
            self.set_state(AppState.IDLE)
        finally:
            self._busy = False

    def _wait_first_block(self, first_block) -> bool:
        """Ждать первый блок короткими срезами, чтобы abort прерывал ожидание."""
        deadline = time.monotonic() + self._first_block_timeout
        while True:
            if self._abort_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return bool(first_block.is_set())
            if first_block.wait(min(ABORT_SLICE_S, remaining)):
                return True

    def _stop_session(self) -> None:
        state = self.state
        if state == AppState.ARMING:
            self._cancel_session()
        elif state == AppState.RECORDING:
            self._finalize_session()

    def _cancel_session(self) -> None:
        """Отмена без вставки и без SessionFinished."""
        if self.state not in (AppState.ARMING, AppState.RECORDING):
            return
        self._busy = True
        try:
            self._final_cleanup()
            self.set_state(AppState.IDLE)
            logger.info("recording_cancelled")
        finally:
            self._busy = False

    def _abort_session(self, reason: str) -> None:
        """Прервать сессию по сигналу ОС: буфер выбрасывается, микрофон закрыт.

        SessionFinished не публикуется, текст не вставляется — сессия считается
        несостоявшейся. В лог идёт только причина, без аудио и текста.
        """
        phase = self.state
        if phase in (AppState.ARMING, AppState.RECORDING, AppState.FINALIZING):
            self._busy = True
            try:
                self._final_cleanup()
                self.set_state(AppState.IDLE)
            finally:
                self._busy = False
        else:
            # Даже в IDLE гарантируем закрытый микрофон после сбоя.
            self._final_cleanup()
        logger.info("session_aborted reason=%s phase=%s", reason, phase.value)

    def _restore_session(self) -> None:
        """Снять флаг прерывания. Запись сама не начинается."""
        self._abort_event.clear()
        self._abort_reason = None
        logger.info("session_restored state=%s", self.state.value)

    def _shutdown_session(self, reason: str) -> None:
        """Завершение Windows: прервать сессию и выйти из цикла контроллера."""
        self._abort_session(reason)
        self._clear_last()
        self._stop.set()
        logger.info("shutdown_requested reason=%s", reason)

    def _finalize_session(self) -> None:
        """Завершение записи: trim → STT → текст в on_text, метрики и IDLE.

        Без движка поведение прежнее: только метрики, `chunks=0`, без текста.
        С движком: пустая/короткая речь пропускается, ошибка распознавания
        уводит в ERROR/IDLE и в `on_error`, но приложение остаётся живым.
        Терминальная голосовая «отмена» (`cancelled=True` от постобработки)
        пропускает вставку и все текстовые колбэки, но публикует метрики.

        Гигиена памяти (T-4.10): `speech` и куски модели — это виды на исходный
        PCM, поэтому обнуление делается только после того, как движок закончил
        читать аудио. В `finally` очистка гарантирована и при ошибке движка,
        при mute, при early-return; текст в атрибутах не остаётся.
        """
        self._busy = True
        self.set_state(AppState.FINALIZING)
        audio_seconds = 0.0
        chunks = 0
        decode_seconds = 0.0
        chars = 0
        # Ссылки объявлены до try, чтобы finally мог их гарантированно сбросить.
        audio = None
        speech = None
        parts: list[str] = []
        text = None
        try:
            audio = self._audio.stop() if self._audio is not None else None
            samples = len(audio) if audio is not None else 0
            audio_seconds = samples / float(self._sample_rate) if samples else 0.0
            self._sounds_stop()

            try:
                speech = self._prepare_speech(audio, audio_seconds)
            except MutedMicError as exc:
                self._report_error("muted_mic", exc)
                return
            if speech is not None and self._engine is not None:
                self.set_state(AppState.TRANSCRIBING)
                model_chunks = split_for_model(
                    speech, self._sample_rate, self._max_chunk_seconds
                )
                if len(model_chunks) > 1:
                    logger.info(
                        "stt_split chunks=%d speech_ms=%.0f",
                        len(model_chunks),
                        len(speech) * 1000.0 / self._sample_rate,
                    )
                started = time.monotonic()
                try:
                    for chunk in model_chunks:
                        parts.append(
                            self._engine.transcribe(chunk, self._sample_rate)
                        )
                except Exception as exc:  # noqa: BLE001 — движок может падать как угодно
                    self._report_engine_error(exc)
                    return
                decode_seconds = time.monotonic() - started
                chunks = len(model_chunks)
                text, cancelled = self._unpack_postprocess(
                    self._apply_postprocess(join_transcripts(parts))
                )
                if cancelled:
                    # Голосовая «отмена»: текст не вставляется, не светится
                    # в on_text/history и не затирает предыдущую вставку.
                    # Метрики и IDLE — обычные для завершённой сессии.
                    chars = 0
                    logger.info("voice_cancel_applied")
                else:
                    chars = len(text)
                    if text:
                        self._emit_text(text)
                        self._inject(text)
                logger.info(
                    "stt_finished chars=%d chunks=%d decode_ms=%.0f",
                    chars,
                    chunks,
                    decode_seconds * 1000.0,
                )

            event = SessionFinished(
                audio_seconds=audio_seconds,
                chunks=chunks,
                decode_seconds=decode_seconds,
                chars=chars,
            )
            if self._on_event is not None:
                self._on_event(event)
            self.post(event)
            logger.info(
                "session_finished audio_seconds=%.3f chunks=%d chars=%d",
                audio_seconds,
                chunks,
                chars,
            )
        except Exception as exc:
            logger.exception("audio_stop_failed detail=%s", type(exc).__name__)
            self._sounds_error()
            self.set_state(AppState.ERROR)
        finally:
            # Сначала текст: вставлять/эмитить уже закончили, ссылку не держим.
            # `wipe_text` best-effort (str иммутабельна) — главное не хранить.
            text = wipe_text(text)
            parts.clear()
            del text, parts
            # PCM обнуляем ПОСЛЕ STT: `speech`/куски — виды на тот же буфер,
            # а теперь они больше не нужны движку. Ошибки/пустая сессия — тоже
            # через finally, чтобы сырой аудиофрагмент не уцелел в памяти.
            wipe_array(audio)
            wipe_array(speech)
            del audio, speech
            drop_and_collect()
            self._final_cleanup()
            self.set_state(AppState.IDLE)
            self._busy = False

    def _prepare_speech(self, audio, audio_seconds: float):
        """Обрезать тишину и отсеять короткие записи; молчащий микрофон — ошибка.

        Полная тишина дольше `MUTED_MIN_SECONDS` — это `MutedMicError`, а не
        пустой успех: иначе выключенный микрофон выглядел бы как нормальная
        сессия без текста. Короткая пауза (<2.5 с) ошибкой не считается.
        """
        if audio is None or len(audio) == 0:
            return None

        trimmed = trim_silence(audio, self._sample_rate)
        min_samples = max(int(self._sample_rate * MIN_SPEECH_SECONDS), 1)
        if len(trimmed) == 0:
            if self._detect_muted_mic and audio_seconds >= MUTED_MIN_SECONDS:
                raise MutedMicError(
                    detail=f"silent_audio audio_seconds={audio_seconds:.3f}"
                )
            logger.info("stt_skipped reason=silence")
            return None
        if len(trimmed) < min_samples:
            logger.info("stt_skipped reason=too_short trimmed=%d", len(trimmed))
            return None

        logger.info(
            "stt_audio audio_ms=%.0f speech_ms=%.0f",
            len(audio) * 1000.0 / self._sample_rate,
            len(trimmed) * 1000.0 / self._sample_rate,
        )
        return trimmed

    def _emit_text(self, text: str) -> None:
        """Отдать текст дальше; текст не логируется и в события не попадает."""
        if self._on_text is None:
            return
        try:
            self._on_text(text)
        except Exception as exc:  # noqa: BLE001 — колбэк не должен ронять контроллер
            logger.warning("on_text_failed error=%s", type(exc).__name__)

    def _apply_postprocess(self, text: str) -> "str | _Processed":
        """Постобработка без imports из `postprocess`: str или text/cancelled.

        Ошибка колбэка и неизвестный тип — как раньше: исходный текст и
        отсутствие отмены. Сам текст в лог не попадает.
        """
        if not text or self._postprocess is None:
            return text
        try:
            processed = self._postprocess(text)
        except Exception as exc:  # noqa: BLE001 — постобработка не обязательна
            logger.warning("postprocess_failed error=%s", type(exc).__name__)
            return text
        if isinstance(processed, str):
            result = processed.strip()
            logger.debug(
                "postprocess_applied chars_in=%d chars_out=%d", len(text), len(result)
            )
            return result
        processed_text = getattr(processed, "text", None)
        if isinstance(processed_text, str):
            result = processed_text.strip()
            logger.debug(
                "postprocess_applied chars_in=%d chars_out=%d", len(text), len(result)
            )
            return _Processed(
                result, cancelled=bool(getattr(processed, "cancelled", False))
            )
        logger.warning(
            "postprocess_non_text type=%s", type(processed).__name__
        )
        return text

    @staticmethod
    def _unpack_postprocess(outcome) -> tuple[str, bool]:
        """Привести `_apply_postprocess` к паре (текст, отмена), без падений."""
        if isinstance(outcome, str):
            return outcome.strip(), False
        text = getattr(outcome, "text", None)
        if isinstance(text, str):
            return text.strip(), bool(getattr(outcome, "cancelled", False))
        return "", False

    def _capture_injection_target(self) -> None:
        """Запомнить окно для вставки; сбой не мешает начать запись."""
        if self._injector is None:
            return
        capture = getattr(self._injector, "capture_target", None)
        if not callable(capture):
            return
        try:
            capture()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "injection_target_capture_failed error=%s", type(exc).__name__
            )

    def _inject(self, text: str) -> None:
        """Вставить текст в активное окно; ошибка не отменяет метрики сессии.

        История (``on_injected``) записывается только после удачной вставки:
        при отсутствии инжектора или его ошибке колбэк не вызывается.
        """
        if self._injector is None:
            return
        self.set_state(AppState.INJECTING)
        try:
            self._injector.inject(text)
        except Exception as exc:  # noqa: BLE001 — InjectionError и любые сбои
            self._report_injection_error(exc)
        else:
            logger.info("injection_done chars=%d", len(text))
            self._notify_injected(text)

    def _notify_injected(self, text: str) -> None:
        """Отдать текст в историю; в лог — только тип ошибки колбэка."""
        if self._on_injected is None:
            return
        try:
            self._on_injected(text)
        except Exception as exc:  # noqa: BLE001 — история не роняет сессию
            logger.warning("on_injected_failed error=%s", type(exc).__name__)

    def _run_last_action(self, method: str) -> None:
        """Действие над последним результатом вне сессии.

        Во время записи/финализации событие игнорируется, чтобы не сбить
        состояние. Ошибка — через `on_error` (трей) и возврат в IDLE.
        """
        if self.state not in (AppState.IDLE, AppState.ERROR):
            logger.info("%s_ignored state=%s", method, self.state.value)
            return
        if self._injector is None:
            return
        action = getattr(self._injector, method, None)
        if not callable(action):
            logger.info("%s_unavailable", method)
            return
        try:
            action()
        except Exception as exc:  # noqa: BLE001 — InjectionError и прочие сбои
            self._report_error(f"{method}_failed", exc)
            self.set_state(AppState.IDLE)
            return
        logger.info("%s_done", method)

    def _clear_last(self) -> None:
        """Забыть последний результат (новая диктовка, quit, shutdown)."""
        if self._injector is None:
            return
        clear = getattr(self._injector, "clear_last", None)
        if not callable(clear):
            return
        try:
            clear()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "last_result_clear_failed error=%s", type(exc).__name__
            )

    def _report_engine_error(self, exc: BaseException) -> None:
        """Ошибка распознавания: ERROR, звук, on_error; в лог — только тип."""
        self._report_error("stt_failed", exc)

    def _report_injection_error(self, exc: BaseException) -> None:
        """Ошибка вставки: ERROR, звук, on_error; в лог — только тип."""
        self._report_error("injection_failed", exc)

    def _report_error(self, marker: str, exc: BaseException) -> None:
        logger.warning("%s error=%s", marker, type(exc).__name__)
        self._sounds_error()
        self.set_state(AppState.ERROR)
        self._notify_error(exc)

    def _notify_error(self, exc: BaseException) -> None:
        """Отдать ошибку в on_error (трей); сбой колбэка не роняет контроллер."""
        if self._on_error is None:
            return
        try:
            self._on_error(exc)
        except Exception as callback_exc:  # noqa: BLE001
            logger.warning("on_error_failed error=%s", type(callback_exc).__name__)

    def _check_auto_stop(self) -> None:
        if (
            self.state == AppState.RECORDING
            and self._max_record_seconds > 0
            and time.monotonic() - self._session_start >= self._max_record_seconds
        ):
            logger.info("auto_stop reached=%ds", self._max_record_seconds)
            self._finalize_session()

    def _check_idle_unload(self) -> None:
        """Выгрузить модель после простоя: только в IDLE и при лимите > 0.

        Controller — один поток, но `close()` идёт под lock движка; следующий
        `transcribe()` загрузит модель заново. В ARMING/RECORDING/FINALIZING/
        TRANSCRIBING/INJECTING выгрузки нет.
        """
        if self._unload_after_s <= 0 or self._engine is None:
            return
        if self.state is not AppState.IDLE:
            return
        loaded = getattr(self._engine, "is_loaded", None)
        if loaded is not None:
            try:
                if not bool(loaded):
                    return
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "stt_idle_check_failed error=%s", type(exc).__name__
                )
                return
        idle = getattr(self._engine, "idle_seconds", None)
        if not callable(idle):
            return
        try:
            idle_s = float(idle())
        except Exception as exc:  # noqa: BLE001
            logger.debug("stt_idle_check_failed error=%s", type(exc).__name__)
            return
        if idle_s < self._unload_after_s:
            return
        try:
            self._engine.close()
        except Exception as exc:  # noqa: BLE001 — не роняем контроллер
            logger.warning("stt_unload_failed error=%s", type(exc).__name__)
            return
        logger.info("stt_model_unloaded idle_s=%.1f", idle_s)

    def _final_cleanup(self) -> None:
        """Всегда закрывать микрофон и снимать busy; обнулить брошенный PCM."""
        if self._audio is not None:
            try:
                stopped = self._audio.stop()
            except Exception:
                pass
            else:
                # stop() может вернуть PCM, который никто не использует
                # (отмена/abort/ошибка/повторный вызов): не оставляем его
                # в памяти сырым. Нормальная сессия уже стёрла его выше.
                wipe_array(stopped)
                del stopped
            try:
                self._audio.close()
            except Exception:
                pass
        self._busy = False

    def _sounds_start(self) -> None:
        if self._sounds is not None:
            self._sounds.start()

    def _sounds_stop(self) -> None:
        if self._sounds is not None:
            self._sounds.stop()

    def _sounds_error(self) -> None:
        if self._sounds is not None:
            self._sounds.error()
