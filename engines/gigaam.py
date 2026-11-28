"""Ленивая обёртка над `giga_core.Engine` для конвейера GovoRun.

Модель не загружается при импорте и при создании объекта: ONNX Runtime,
`giga_core` и numpy поднимаются только в первом `load()`/`transcribe()`.
Так `import app` остаётся быстрым, а трей появляется до готовности модели.

Распознанный текст никуда не логируется: в лог идут только размеры и тайминги.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from core import paths
from core.cpu import resolve_threads
from core.errors import EngineError, ModelError

logger = logging.getLogger(__name__)

WARMUP_SECONDS = 1.0
SUPPORTED_SAMPLE_RATE = 16000


class GigaAMEngine:
    """GigaAM v3 e2e RNNT (ONNX int8) за контрактом `engines.base.STTEngine`."""

    def __init__(
        self,
        model_dir: str | Path | None = None,
        threads: int = 0,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._model_dir = (
            Path(model_dir) if model_dir is not None else paths.model_dir()
        )
        self._threads = resolve_threads(threads or 0)
        self._clock = clock if clock is not None else time.monotonic
        self._engine: Any | None = None
        self._warmed = False
        self._lock = threading.RLock()
        self._last_used = self._clock()
        # Метрики для BASELINE и лога; текст сюда не попадает.
        self.load_seconds = 0.0
        self.warmup_seconds = 0.0
        self.last_decode_seconds = 0.0

    # ------------------------------------------------------------------ #
    # Свойства
    # ------------------------------------------------------------------ #

    @property
    def model_dir(self) -> Path:
        """Папка модели, с которой работает движок."""
        return self._model_dir

    @property
    def threads(self) -> int:
        """Фактическое число потоков ONNX Runtime (0 из конфига уже разрешён)."""
        return self._threads

    @property
    def is_loaded(self) -> bool:
        return self._engine is not None

    @property
    def last_used(self) -> float:
        """Монотонная метка последнего успешного load/transcribe."""
        return self._last_used

    def idle_seconds(self) -> float:
        """Секунды с последнего использования; 0 — модель не загружена."""
        with self._lock:
            if self._engine is None:
                return 0.0
            return max(0.0, self._clock() - self._last_used)

    # ------------------------------------------------------------------ #
    # Жизненный цикл
    # ------------------------------------------------------------------ #

    def load(self) -> None:
        """Загрузить модель один раз. Ошибки — только `ModelError`."""
        with self._lock:
            if self._engine is not None:
                return
            started = self._clock()
            engine = self._create_engine()
            self._engine = engine
            self.load_seconds = self._clock() - started
            self._last_used = self._clock()
            logger.info(
                "stt_model_loaded load_ms=%.0f threads=%d",
                self.load_seconds * 1000.0,
                self._threads,
            )

    def _create_engine(self) -> Any:
        """Создать `giga_core.Engine`; тяжёлые импорты — только здесь."""
        model_dir = self._model_dir
        if not (model_dir / f"{paths.MODEL_BASENAME}.yaml").is_file():
            raise ModelError(
                detail=f"model_missing dir={model_dir}",
                user_message=(
                    "Не нашёл модель GigaAM. Положите папку "
                    f"{paths.MODEL_FOLDER} в models/ или model/ рядом с программой."
                ),
            )
        try:
            import giga_core
        except Exception as exc:  # noqa: BLE001 — причина важна целиком
            raise ModelError(
                detail=f"giga_core_import_failed type={type(exc).__name__}",
                user_message=(
                    "Не удалось загрузить модуль распознавания. "
                    "Проверьте установку onnxruntime, sentencepiece и pyyaml."
                ),
            ) from exc
        try:
            return giga_core.Engine(str(model_dir), threads=self._threads)
        except FileNotFoundError as exc:
            raise ModelError(
                detail=f"model_files_missing type={type(exc).__name__}"
            ) from exc
        except ImportError as exc:
            raise ModelError(
                detail=f"onnxruntime_missing type={type(exc).__name__}",
                user_message=(
                    "Не установлен onnxruntime — без него распознавание невозможно."
                ),
            ) from exc
        except Exception as exc:  # noqa: BLE001 — модель может падать по-разному
            raise ModelError(
                detail=f"model_load_failed type={type(exc).__name__}"
            ) from exc

    def warmup(self) -> None:
        """Один прогон на 1 с нулей; выполняется один раз после загрузки."""
        self.load()
        with self._lock:
            if self._warmed or self._engine is None:
                return
            import numpy as np

            started = self._clock()
            try:
                self._engine.transcribe_wave(
                    np.zeros(int(SUPPORTED_SAMPLE_RATE * WARMUP_SECONDS), dtype=np.float32)
                )
            except Exception as exc:  # noqa: BLE001
                raise EngineError(
                    detail=f"warmup_failed type={type(exc).__name__}",
                    user_message=(
                        "Модель загрузилась, но не отвечает. Перезапустите GovoRun."
                    ),
                ) from exc
            self._warmed = True
            self.warmup_seconds = self._clock() - started
            logger.info("stt_warmup_done warmup_ms=%.0f", self.warmup_seconds * 1000.0)

    def apply_threads(self, threads: int) -> bool:
        """Сменить число потоков; загруженная модель будет перезагружена."""
        new_threads = resolve_threads(int(threads or 0))
        with self._lock:
            if new_threads == self._threads:
                return False
            if self._engine is not None:
                self.close()
            self._threads = new_threads
        logger.info("stt_threads_updated threads=%d reload_required=%s", new_threads, self.is_loaded)
        return True

    def close(self) -> None:
        """Отпустить модель; повторный вызов безопасен."""
        with self._lock:
            engine = self._engine
            self._engine = None
            self._warmed = False
        if engine is not None:
            # У giga_core.Engine нет своего close(): сессии ONNX освобождает GC.
            del engine
            logger.info("stt_model_closed")

    # ------------------------------------------------------------------ #
    # Распознавание
    # ------------------------------------------------------------------ #

    def transcribe(self, wav: Any, sr: int) -> str:
        """Распознать моно-волну 16 кГц и вернуть строку."""
        if int(sr) != SUPPORTED_SAMPLE_RATE:
            raise EngineError(
                detail=f"unsupported_sample_rate sr={sr}",
                user_message="Движок принимает только запись 16 кГц.",
            )
        samples = self._as_mono(wav)
        if samples.size == 0:
            return ""

        self.load()
        self.warmup()

        with self._lock:
            engine = self._engine
            if engine is None:  # close() успел между warmup и decode
                raise EngineError(detail="engine_closed")
            started = self._clock()
            try:
                text = engine.transcribe_wave(samples)
            except Exception as exc:  # noqa: BLE001
                raise EngineError(
                    detail=f"decode_failed type={type(exc).__name__}"
                ) from exc
            self.last_decode_seconds = self._clock() - started
            self._last_used = self._clock()
        if not isinstance(text, str):
            text = "" if text is None else str(text)
        logger.info(
            "stt_decode_done chars=%d decode_ms=%.0f",
            len(text),
            self.last_decode_seconds * 1000.0,
        )
        return text

    @staticmethod
    def _as_mono(wav: Any) -> Any:
        """Привести вход к 1-D float32; стерео и другой формат — `EngineError`."""
        import numpy as np

        try:
            data = np.asarray(wav, dtype=np.float32)
        except (TypeError, ValueError) as exc:
            raise EngineError(
                detail=f"bad_audio type={type(exc).__name__}",
                user_message="Не удалось прочитать запись для распознавания.",
            ) from exc
        if data.ndim == 2:
            if data.shape[1] != 1:
                raise EngineError(
                    detail=f"bad_channels shape={data.shape}",
                    user_message="Движок принимает только моно-запись 16 кГц.",
                )
            data = data[:, 0]
        elif data.ndim != 1:
            raise EngineError(detail=f"bad_shape ndim={data.ndim}")
        return data.astype(np.float32, copy=False)
