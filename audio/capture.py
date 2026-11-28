"""Ленивый захват аудио: InputStream открывается только на запись и всегда закрывается после."""
from __future__ import annotations

import logging
import threading
from collections import deque
from typing import Optional

import numpy as np

try:
    import sounddevice as sd
except Exception as exc:  # pragma: no cover — окружение без sounddevice
    sd = None
    _IMPORT_ERROR = exc
else:
    _IMPORT_ERROR = None

from audio.endpoints import InputDevice, find_input_device, resolve_input_device
from audio.resample import resample_to_16k
from core.errors import AudioError
from core.memory import wipe_array

logger = logging.getLogger(__name__)


class AudioCapture:
    """
    Ленивый аудиозахват без предзаписи.

    Поток PortAudio открывается в `start()` и **всегда** закрывается в `stop()`
    или при исключении. В состоянии IDLE поток не существует.
    """

    def __init__(
        self,
        samplerate: int = 16000,
        channels: int = 1,
        blocksize: int = 512,
        latency: str = "low",
        dtype: str = "float32",
        max_record_seconds: int = 120,
        device: Optional[str] = None,
        device_hostapi: Optional[str] = None,
        prefer_communication_device: bool = True,
    ) -> None:
        if _IMPORT_ERROR is not None:
            raise AudioError(f"sounddevice недоступен: {_IMPORT_ERROR}")

        self._target_samplerate = samplerate
        self._channels = channels
        self._blocksize = blocksize
        self._latency = latency
        self._dtype = dtype
        self._max_record_seconds = max_record_seconds
        self._device = device
        self._device_hostapi = device_hostapi
        self._prefer_communication_device = bool(prefer_communication_device)

        # Поток и буфер
        self._stream: Optional[sd.InputStream] = None
        self._buffer: deque[np.ndarray] = deque()
        self._buffer_lock = threading.Lock()
        self._overflow = False
        self._last_peak_dbfs = float("-inf")
        self._last_rms_dbfs = float("-inf")

        # Событие первого аудиоблока (для T-1.6 — звуковой сигнал)
        self.first_block = threading.Event()

        # Нативная частота (устанавливается при открытии потока)
        self._native_samplerate: Optional[int] = None
        self._needs_resample = False
        # HFP-предупреждение — не чаще одного раза за сессию (open).
        self._hfp_warned = False

    # ------------------------------------------------------------------ #
    # Статические утилиты
    # ------------------------------------------------------------------ #

    @staticmethod
    def list_devices() -> list[dict]:
        """Вернуть список входных устройств sounddevice."""
        if sd is None:
            raise AudioError("sounddevice недоступен")
        devices = sd.query_devices()
        return [
            {"index": i, "name": d["name"], "hostapi": d["hostapi"], "max_input_channels": d["max_input_channels"]}
            for i, d in enumerate(devices)
            if d["max_input_channels"] > 0
        ]

    # ------------------------------------------------------------------ #
    # Управление потоком
    # ------------------------------------------------------------------ #

    def open(self, device: Optional[int | str] = None) -> None:
        """Открыть InputStream. Не начинает запись — только готовит поток.

        Устройство резолвится заново на каждый `open()`: explicit name+hostapi →
        communications → console → default sounddevice. Сохранённых индексов
        нет, поэтому переподключение USB/BT не ломает выбор.
        """
        if self._stream is not None:
            return  # идемпотентно

        dev, resolved = self._resolve_device(device)
        logger.info(
            "audio_device_resolved name=%s hostapi=%s role=%s",
            resolved.name or "default",
            resolved.hostapi or "default",
            resolved.role,
        )
        self._hfp_warned = False

        active_dev = dev
        try:
            self._open_stream(dev)
        except AudioError:
            if dev is None:
                raise
            # Устройство исчезло между резолвом и open — пробуем default.
            logger.warning(
                "audio_device_fallback_default name=%s",
                resolved.name or "default",
            )
            self._open_stream(None)
            active_dev = None
            resolved = InputDevice(None, None, "default")

        self._warn_hfp_once(resolved, active_dev)

    def _open_stream(self, dev) -> None:
        """Открыть поток: сначала 16 кГц, при PortAudioError — native rate."""
        try:
            self._stream = sd.InputStream(
                device=dev,
                samplerate=self._target_samplerate,
                channels=self._channels,
                blocksize=self._blocksize,
                latency=self._latency,
                dtype=self._dtype,
                callback=self._callback,
            )
            self._native_samplerate = self._target_samplerate
            self._needs_resample = False
            logger.debug("audio_stream_opened samplerate=%d device=%s", self._target_samplerate, dev)
            return
        except sd.PortAudioError as error:
            first_error = error
        except Exception as exc:
            raise AudioError(
                detail=f"audio_open_failed type={type(exc).__name__}"
            ) from exc

        # Fallback: native samplerate устройства + ресемплинг позже
        try:
            if dev is None:
                native_sr = int(sd.query_devices(kind="input")["default_samplerate"])
            else:
                native_sr = int(sd.query_devices(dev)["default_samplerate"])
        except Exception as query_exc:
            raise AudioError(
                detail=f"device_query_failed type={type(query_exc).__name__}",
                user_message=(
                    "Не удалось получить параметры микрофона. "
                    "Проверьте, что устройство подключено."
                ),
            ) from query_exc

        logger.debug("audio_fallback_rate target=%d native=%d error=%s", self._target_samplerate, native_sr, first_error)

        try:
            self._stream = sd.InputStream(
                device=dev,
                samplerate=native_sr,
                channels=self._channels,
                blocksize=self._blocksize,
                latency=self._latency,
                dtype=self._dtype,
                callback=self._callback,
            )
            self._native_samplerate = native_sr
            self._needs_resample = (native_sr != self._target_samplerate)
            logger.debug("audio_stream_opened_fallback samplerate=%d needs_resample=%s", native_sr, self._needs_resample)
        except Exception as exc2:
            raise AudioError(f"Не удалось открыть аудиопоток: {exc2}") from exc2

    def _resolve_device(self, override=None) -> tuple[Optional[int | str], InputDevice]:
        """Резолв устройства на текущий open; возвращает (dev, описание)."""
        if override is not None:
            if isinstance(override, str):
                match = find_input_device(override)
                if match is not None:
                    return match.query, InputDevice(
                        match.name, match.hostapi, "explicit"
                    )
                return override, InputDevice(override, None, "explicit")
            return override, InputDevice(None, None, "legacy")

        config = {
            "audio": {
                "device": self._device,
                "device_hostapi": self._device_hostapi,
                "prefer_communication_device": self._prefer_communication_device,
            }
        }
        try:
            resolved = resolve_input_device(config)
        except Exception as exc:  # noqa: BLE001 — резолв не должен мешать записи
            logger.warning(
                "audio_device_resolve_failed error=%s", type(exc).__name__
            )
            resolved = InputDevice(None, None, "default")
        return resolved.query, resolved

    def _warn_hfp_once(self, resolved: InputDevice, dev) -> None:
        """Один warning за сессию, если устройство похоже на Bluetooth HFP."""
        if self._hfp_warned or not self._native_samplerate:
            return
        if self._native_samplerate > 16000:
            return
        name = resolved.name or self._device_name(dev)
        if not name:
            return
        lowered = name.casefold()
        if any(
            token in lowered
            for token in ("hands-free", "handsfree", "bluetooth", "hfp")
        ):
            logger.warning(
                "audio_hfp_device name=%s samplerate=%d recording_continues=true",
                name,
                self._native_samplerate,
            )
            self._hfp_warned = True

    @staticmethod
    def _device_name(dev) -> str:
        try:
            info = (
                sd.query_devices(kind="input")
                if dev is None
                else sd.query_devices(dev)
            )
        except Exception:
            return ""
        if isinstance(info, dict):
            return str(info.get("name") or "")
        return ""

    def close(self) -> None:
        """Идемпотентное закрытие потока."""
        if self._stream is None:
            return
        try:
            self._stream.close()
        except Exception as exc:  # pragma: no cover — лучшая попытка
            logger.debug("audio_stream_close_error error=%s", exc)
        finally:
            self._stream = None
            self._native_samplerate = None
            self._needs_resample = False

    @property
    def is_open(self) -> bool:
        return self._stream is not None

    @property
    def last_peak_dbfs(self) -> float:
        """Пиковый уровень последнего аудиоблока (для live-индикатора)."""
        return self._last_peak_dbfs

    @property
    def last_rms_dbfs(self) -> float:
        """RMS последнего аудиоблока (для live-индикатора)."""
        return self._last_rms_dbfs

    def apply_settings(
        self,
        *,
        device: Optional[str] = None,
        device_hostapi: Optional[str] = None,
        prefer_communication_device: bool = True,
    ) -> bool:
        """Применить выбор устройства на лету.

        Возвращает False, если поток уже открыт: менять устройство во время
        записи нельзя, новые настройки применятся при следующем open(). Для
        выбора устройства вне записи (обычный случай) обновляет поля.
        """
        self._device = device
        self._device_hostapi = device_hostapi
        self._prefer_communication_device = bool(prefer_communication_device)
        return not self.is_open

    # ------------------------------------------------------------------ #
    # Запись
    # ------------------------------------------------------------------ #

    def start(self) -> None:
        """Начать запись: открыть поток (если не открыт) и запустить."""
        if not self.is_open:
            self.open()
        self.first_block.clear()
        self._overflow = False
        with self._buffer_lock:
            self._buffer.clear()
        self._stream.start()
        self._last_peak_dbfs = float("-inf")
        self._last_rms_dbfs = float("-inf")
        logger.debug("audio_capture_started")

    def stop(self) -> np.ndarray:
        """
        Остановить запись, закрыть поток и вернуть накопленный аудиобуфер
        как float32 mono массив 16 кГц. Если поток работал на native rate
        (fallback из-за PortAudioError), автоматически ресемплируем.

        Гигиена памяти (T-4.10): `np.concatenate` создаёт новый массив, поэтому
        сразу после склейки `deque` очищается, а исходные блоки обнуляются —
        `AudioCapture` не удерживает ссылки на сырые куски после `stop()`.
        """
        if not self.is_open:
            with self._buffer_lock:
                self._buffer.clear()
            return np.array([], dtype=np.float32)

        # Сохраняем параметры до close() — он их сбрасывает
        native_sr = self._native_samplerate
        needs_resample = self._needs_resample

        try:
            self._stream.stop()
        finally:
            self.close()

        with self._buffer_lock:
            if not self._buffer:
                return np.array([], dtype=np.float32)
            # Забрали блоки и тут же очистили очередь: дальше живёт только
            # новая склейка, исходники в буфере не остаются.
            blocks = list(self._buffer)
            self._buffer.clear()
        try:
            audio = np.concatenate(blocks, axis=0).astype(np.float32)
        finally:
            for block in blocks:
                wipe_array(block)
            del blocks

        # Приводим к mono (1D) если каналов 1
        if audio.ndim == 2 and audio.shape[1] == 1:
            audio = audio[:, 0]

        # Fallback: ресемплинг к целевой частоте (16 кГц)
        if needs_resample and native_sr:
            audio = resample_to_16k(audio, native_sr)
            logger.debug("audio_resampled from=%d to=%d frames=%d", native_sr, self._target_samplerate, len(audio))

        logger.debug("audio_capture_stopped frames=%d overflow=%s", len(audio), self._overflow)
        return audio

    # ------------------------------------------------------------------ #
    # Внутреннее: колбэк PortAudio
    # ------------------------------------------------------------------ #

    def _callback(self, indata: np.ndarray, frames: int, time_info, status) -> None:
        """Колбэк PortAudio: только копирование блока и логирование status."""
        if status:
            # input overflow/underflow — в debug, не роняем поток
            logger.debug("audio_callback_status status=%s", status)
            if "overflow" in str(status).lower():
                self._overflow = True

        # Копируем блок (indata может быть переиспользован PortAudio)
        block = indata.copy()
        try:
            flat = block.reshape(-1)
            if flat.size:
                peak = float(np.max(np.abs(flat)))
                rms = float(np.sqrt(np.mean(np.square(flat, dtype=np.float64))))
                self._last_peak_dbfs = 20.0 * np.log10(max(peak, 1e-10))
                self._last_rms_dbfs = 20.0 * np.log10(max(rms, 1e-10))
        except Exception:  # noqa: BLE001 — индикатор не должен ломать запись
            pass

        with self._buffer_lock:
            # Проверка лимита длительности
            max_frames = self._max_record_seconds * self._native_samplerate
            current_frames = sum(b.shape[0] for b in self._buffer)
            if current_frames + block.shape[0] > max_frames:
                # Авто-стоп при превышении лимита
                self._overflow = True
                # Добавляем только то, что влезает
                remaining = max_frames - current_frames
                if remaining > 0:
                    self._buffer.append(block[:remaining])
                # Сигнализируем остановку — поток закроется в stop()
            else:
                self._buffer.append(block)

        # Сигнализируем о первом блоке (для звукового сигнала T-1.6)
        if not self.first_block.is_set():
            self.first_block.set()

    # ------------------------------------------------------------------ #
    # Свойства для внешнего кода
    # ------------------------------------------------------------------ #

    @property
    def native_samplerate(self) -> Optional[int]:
        """Частота, на которой реально работает поток (после open)."""
        return self._native_samplerate

    @property
    def needs_resample(self) -> bool:
        """Нужен ли ресемплинг к 16 кГц."""
        return self._needs_resample

    @property
    def overflow(self) -> bool:
        """Был ли overflow (превышение лимита или input overflow)."""
        return self._overflow