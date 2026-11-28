"""Контракт STT-движка GovoRun.

Модуль намеренно не импортирует onnxruntime, numpy и `giga_core`: импорт
`engines.base` (и `engines.gigaam`) не должен замедлять старт приложения и
не должен поднимать ONNX Runtime до первого распознавания.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:  # pragma: no cover — только для аннотаций
    import numpy as np

    Wave = np.ndarray
else:  # во время работы тип не нужен, тяжёлый импорт не тянем
    Wave = Any


@runtime_checkable
class STTEngine(Protocol):
    """Минимальный контракт движка распознавания речи."""

    @property
    def is_loaded(self) -> bool:
        """True, если модель уже в памяти и готова к распознаванию."""
        ...

    def load(self) -> None:
        """Загрузить модель. Может вызываться повторно — без второго экземпляра."""
        ...

    def warmup(self) -> None:
        """Один прогревочный прогон; повторные вызовы не делают работу."""
        ...

    def transcribe(self, wav: Wave, sr: int) -> str:
        """Распознать моно-волну 16 кГц. Вернуть строку (возможно пустую)."""
        ...

    def close(self) -> None:
        """Освободить модель. Идемпотентно."""
        ...
