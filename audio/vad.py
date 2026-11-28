"""Энергетический VAD и обрезка тишины без записи аудио на диск."""
from __future__ import annotations

import numpy as np

# Параметры кадрирования по умолчанию
FRAME_MS = 20
HOP_MS = 10
ADAPTIVE_OFFSET_DB = 8.0
ADAPTIVE_FLOOR_DB = -50.0
HANGOVER_START_MS = 150
HANGOVER_END_MS = 300


def _to_mono(x: np.ndarray) -> np.ndarray:
    """Привести вход к 1D float32."""
    if not isinstance(x, np.ndarray):
        raise TypeError("wav должен быть np.ndarray")
    if x.ndim == 2:
        if x.shape[1] == 1:
            x = x[:, 0]
        elif x.shape[1] == 2:
            x = (x[:, 0] + x[:, 1]) * 0.5
        else:
            x = np.mean(x, axis=1)
    elif x.ndim != 1:
        raise ValueError(f"Неподдерживаемая размерность: {x.ndim}")
    return x.astype(np.float32, copy=False)


def _frame_db(x: np.ndarray, sr: int, frame_ms: int, hop_ms: int) -> np.ndarray:
    """RMS каждого кадра в дБ (20 мс кадр, 10 мс hop)."""
    frame_len = max(1, int(round(sr * frame_ms / 1000.0)))
    hop_len = max(1, int(round(sr * hop_ms / 1000.0)))
    if len(x) < frame_len:
        return np.array([], dtype=np.float64)

    num_frames = 1 + (len(x) - frame_len) // hop_len
    # as_strided: представление без копирования, дешёвое на длинных файлах
    frames = np.lib.stride_tricks.as_strided(
        x,
        shape=(num_frames, frame_len),
        strides=(x.strides[0] * hop_len, x.strides[0]),
        writeable=False,
    )
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1))
    return 20.0 * np.log10(np.maximum(rms, 1e-10))


def trim_silence(
    wav: np.ndarray,
    sr: int,
    threshold_db: float = -45.0,
    min_speech_ms: int = 250,
) -> np.ndarray:
    """
    Обрезать тишину в начале и конце записи, вернуть речевой фрагмент.

    Алгоритм:
      1. Кадры 20 мс с шагом 10 мс, RMS в дБ.
      2. Адаптивный порог: max(p20(уровень кадров) + 8 дБ, threshold_db),
         при этом p20 не опускается ниже -50 дБ.
      3. Найти первый и последний кадры речи; добавить hangover
         150 мс в начале и 300 мс в конце.
      4. Если длительность речи < min_speech_ms — вернуть пустой массив.

    Аудио на диск не пишется; возвращается float32 mono срез входного сигнала.
    """
    x = _to_mono(wav)
    if x.size == 0 or sr <= 0:
        return np.array([], dtype=np.float32)

    db = _frame_db(x, sr, FRAME_MS, HOP_MS)
    if db.size == 0:
        return np.array([], dtype=np.float32)

    # Адаптивный порог: 20-й перцентиль + 8 дБ, не ниже -50 дБ.
    # Порог поднимается в шумной записи, ноnever опускается ниже
    # пользовательского threshold_db — тихий тон остаётся отсечённым.
    noise_floor = max(float(np.percentile(db, 20)), ADAPTIVE_FLOOR_DB)
    adaptive = max(noise_floor + ADAPTIVE_OFFSET_DB, ADAPTIVE_FLOOR_DB)
    threshold = max(adaptive, threshold_db)

    speech_mask = db > threshold
    speech_idx = np.flatnonzero(speech_mask)
    if speech_idx.size == 0:
        return np.array([], dtype=np.float32)

    hop_len = max(1, int(round(sr * HOP_MS / 1000.0)))
    frame_len = max(1, int(round(sr * FRAME_MS / 1000.0)))

    first = int(speech_idx[0])
    last = int(speech_idx[-1])

    # Длительность «чистой» речи (от первого до последнего речевого кадра)
    speech_ms = (last - first + 1) * hop_len * 1000.0 / sr
    if speech_ms < min_speech_ms:
        return np.array([], dtype=np.float32)

    # Hangover: расширяем область влево и вправо, ограничивая границами сигнала
    start_ms = first * HOP_MS - HANGOVER_START_MS
    end_ms = last * HOP_MS + HANGOVER_END_MS + FRAME_MS
    start = max(0, int(round(sr * start_ms / 1000.0)))
    end = min(len(x), int(round(sr * end_ms / 1000.0)))

    if end <= start:
        return np.array([], dtype=np.float32)

    return x[start:end].astype(np.float32, copy=False)
