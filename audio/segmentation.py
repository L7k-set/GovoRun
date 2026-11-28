"""Нарезка длинной записи по паузам без потери сэмплов.

GigaAM принимает не больше 24–25 с за один проход, поэтому длинную диктовку
режем по естественным паузам. Если паузы нет — жёсткий разрез на пределе
модели: речь не теряется, но слово может разорваться.

Кадрирование то же, что в `audio.vad`: 20 мс кадр, 10 мс шаг. Порог для пауз
берётся на 35 дБ ниже громких кадров (p90), но не ниже -50 дБ: это устойчивее
адаптивного p20, когда паузы занимают меньше 20% записи, и не считает тишиной
ровный громкий тон.
"""
from __future__ import annotations

from typing import Iterable

import numpy as np

FRAME_MS = 20
HOP_MS = 10
MIN_PAUSE_MS = 300
DEFAULT_MAX_SECONDS = 24.0
NOISE_FLOOR_MIN_DB = -50.0
SPEECH_PERCENTILE = 90.0
DYNAMIC_RANGE_DB = 35.0


def _to_mono(wav) -> np.ndarray:
    """Привести вход к 1-D float32; стерео сводится в моно."""
    x = np.asarray(wav, dtype=np.float32)
    if x.ndim == 2:
        x = x[:, 0] if x.shape[1] == 1 else x.mean(axis=1)
    elif x.ndim != 1:
        raise ValueError(f"Неподдерживаемая размерность: {x.ndim}")
    return x.astype(np.float32, copy=False)


def _frame_db(
    x: np.ndarray, sr: int, frame_ms: int, hop_ms: int
) -> tuple[np.ndarray, int, int]:
    """RMS кадров в дБ плюс длины кадра и шага в сэмплах."""
    frame_len = max(1, int(round(sr * frame_ms / 1000.0)))
    hop_len = max(1, int(round(sr * hop_ms / 1000.0)))
    if x.size < frame_len:
        return np.array([], dtype=np.float64), frame_len, hop_len

    num_frames = 1 + (x.size - frame_len) // hop_len
    frames = np.lib.stride_tricks.as_strided(
        x,
        shape=(num_frames, frame_len),
        strides=(x.strides[0] * hop_len, x.strides[0]),
        writeable=False,
    )
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1))
    return 20.0 * np.log10(np.maximum(rms, 1e-10)), frame_len, hop_len


def find_silences_np(
    wav,
    sr: int,
    frame_ms: int = FRAME_MS,
    hop_ms: int = HOP_MS,
    min_pause_ms: int = MIN_PAUSE_MS,
) -> list[tuple[float, float]]:
    """Найти паузы тишины; вернуть список интервалов `(начало, конец)` в секундах.

    Паузы короче `min_pause_ms` отбрасываются. Интервалы не перекрываются и
    идут по возрастанию; границы обрезаны по длительности записи.
    """
    x = _to_mono(wav)
    if x.size == 0 or sr <= 0:
        return []

    db, frame_len, hop_len = _frame_db(x, sr, frame_ms, hop_ms)
    if db.size == 0:
        return []

    speech_level = float(np.percentile(db, SPEECH_PERCENTILE))
    threshold = max(speech_level - DYNAMIC_RANGE_DB, NOISE_FLOOR_MIN_DB)
    silent = db <= threshold

    duration = x.size / float(sr)
    min_pause_s = max(0.0, float(min_pause_ms)) / 1000.0
    pauses: list[tuple[float, float]] = []
    index = 0
    total = int(silent.size)
    while index < total:
        if not silent[index]:
            index += 1
            continue
        start_frame = index
        while index < total and silent[index]:
            index += 1
        end_frame = index - 1
        start_s = start_frame * hop_len / float(sr)
        end_s = min(duration, (end_frame * hop_len + frame_len) / float(sr))
        if end_s - start_s >= min_pause_s:
            pauses.append((start_s, end_s))
    return pauses


def split_for_model(
    wav,
    sr: int,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    min_pause_ms: int = MIN_PAUSE_MS,
) -> list[np.ndarray]:
    """Разрезать запись на куски не длиннее `max_seconds`, предпочитая паузы.

    Возвращает непустой список; склейка кусков даёт исходный сигнал без потерь
    (`np.concatenate(chunks) == wav` по сэмплам). Короткая запись возвращается
    одним куском.
    """
    x = _to_mono(wav)
    if sr <= 0:
        raise ValueError("sr должен быть положительным")
    if max_seconds <= 0:
        raise ValueError("max_seconds должен быть положительным")

    max_samples = max(1, int(round(float(max_seconds) * sr)))
    if x.size <= max_samples:
        return [x]

    pauses = find_silences_np(x, sr, min_pause_ms=min_pause_ms)
    min_chunk = max(1, int(round(0.5 * sr)))
    chunks: list[np.ndarray] = []
    pos = 0
    total = x.size

    while total - pos > max_samples:
        window_end = pos + max_samples
        cut = None
        for start_s, end_s in pauses:
            start = int(round(start_s * sr))
            end = int(round(end_s * sr))
            if end <= pos + min_chunk:
                continue
            if start >= window_end:
                break
            # Долгая тишина покрывает всё окно — режем по пределу модели.
            if start <= pos + min_chunk and end >= window_end:
                cut = window_end
                continue
            middle = (max(start, pos + min_chunk) + min(end, window_end)) // 2
            middle = min(max(middle, pos + min_chunk + 1), window_end)
            if middle <= pos + min_chunk:
                continue
            if cut is None or middle > cut:
                cut = middle
        if cut is None or cut <= pos:
            cut = window_end
        chunks.append(x[pos:cut])
        pos = cut

    chunks.append(x[pos:])
    return chunks


def join_transcripts(parts: Iterable[str]) -> str:
    """Склеить куски распознавания без двойных пробелов и пустых вставок."""
    pieces: list[str] = []
    for part in parts:
        if not isinstance(part, str):
            continue
        piece = " ".join(part.split())
        if piece:
            pieces.append(piece)
    return " ".join(pieces)
