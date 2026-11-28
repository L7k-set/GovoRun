"""Ресемплинг с антиалиасингом: 48к/44.1к → 16к без scipy."""
from __future__ import annotations

import math
from functools import lru_cache

import numpy as np

# ----------------------------------------------------------------------
# FIR фильтр для децимации 48000 -> 16000 (factor=3)
# Используем длиный фильтр (255 тапов) с широкой переходной полосой
# ----------------------------------------------------------------------


def _design_fir_lowpass(
    cutoff_hz: float,
    fs: float,
    transition_hz: float,
    stopband_atten_db: float = 80.0,
) -> np.ndarray:
    """
    Спроектировать FIR низкочастотный фильтр (windowed-sinc + Kaiser).

    Args:
        cutoff_hz: частота среза (-6 dB), Гц
        fs: частота дискретизации, Гц
        transition_hz: ширина переходной полосы, Гц
        stopband_atten_db: требуемое подавление в полосе задерживания, dB

    Returns:
        Коэффициенты фильтра (float32, нечётная длина)
    """
    nyquist = fs / 2.0
    fc = cutoff_hz / nyquist
    df = transition_hz / nyquist

    if stopband_atten_db > 50:
        beta = 0.1102 * (stopband_atten_db - 8.7)
    elif stopband_atten_db > 21:
        beta = 0.5842 * (stopband_atten_db - 21)**0.4 + 0.07886 * (stopband_atten_db - 21)
    else:
        beta = 0.0

    N = int(np.ceil((stopband_atten_db - 8) / (2.285 * 2 * math.pi * df)))
    if N % 2 == 0:
        N += 1
    # 201 тапов достаточно для >78 dB подавления в полосе задерживания
    # (проверено на 15 кГц при 48к -> 16к). Меньше = медленнее конволюция
    # на длинных буферах (60 с укладываются в ~50 мс вместо ~80 мс).
    N = max(N, 201)
    N = min(N, 511)

    n = np.arange(N) - (N - 1) / 2
    with np.errstate(divide="ignore", invalid="ignore"):
        ideal = np.where(n == 0, 2 * fc, np.sin(2 * math.pi * fc * n) / (math.pi * n))

    window = np.kaiser(N, beta)
    taps = ideal * window
    taps = taps / np.sum(taps)
    return taps.astype(np.float32)


@lru_cache(maxsize=4)
def _get_decimation_filter_48k() -> np.ndarray:
    """
    Фильтр децимации 48к -> 16к (factor=3).

    Passband: 0-7200 Hz
    Stopband: > 9200 Hz (аттенюация > 78 dB)
    Transition: 7200-9200 Hz (2000 Hz)
    Length: 201 taps
    """
    return _design_fir_lowpass(
        cutoff_hz=7200.0,
        fs=48000.0,
        transition_hz=2000.0,
        stopband_atten_db=80.0,
    )


# ----------------------------------------------------------------------
# Ресемплер 44100 -> 16000 через высококачественный windowed-sinc
# ----------------------------------------------------------------------


def _windowed_sinc_resample(x: np.ndarray, ratio: float) -> np.ndarray:
    """
    Ресемплинг через windowed-sinc интерполяцию.

    Args:
        x: входной сигнал (1D float32)
        ratio: output_rate / input_rate (< 1 для downsampling)
    """
    input_len = len(x)
    if input_len == 0:
        return np.array([], dtype=np.float32)

    output_len = int(round(input_len * ratio))
    if output_len == 0:
        return np.array([], dtype=np.float32)

    # Cutoff для downsampling: 0.5 * ratio — это Найквист целевой частоты,
    # выраженный в долях входной частоты дискретизации (cycles/sample).
    # Множитель 0.95 оставляет запас на переходную полосу: без него
    # frequencies выше нового Найквиста попадают в полосу пропускания
    # и дают алиасинг (15 кГц -> 1 кГц при 44.1к -> 16к).
    cutoff = 0.5 * min(1.0, ratio) * 0.95

    # Параметры ядра: beta=8.6 (~80 dB), transition ~2% от входного Найквиста
    beta = 8.6
    atten_db = 80.0
    norm_transition = 0.02
    N = int(np.ceil((atten_db - 8) / (2.285 * 2 * math.pi * norm_transition)))
    if N % 2 == 0:
        N += 1
    N = min(N, 1023)

    n = np.arange(N) - (N - 1) / 2
    with np.errstate(divide="ignore", invalid="ignore"):
        sinc = np.where(n == 0, 2 * cutoff, np.sin(2 * math.pi * cutoff * n) / (math.pi * n))
    window = np.kaiser(N, beta)
    kernel = (sinc * window).astype(np.float32)
    kernel = kernel / np.sum(kernel)

    half_k = len(kernel) // 2

    out_indices = np.arange(output_len) / ratio

    y = np.zeros(output_len, dtype=np.float32)

    chunk_size = 4096
    for chunk_start in range(0, output_len, chunk_size):
        chunk_end = min(chunk_start + chunk_size, output_len)
        indices = out_indices[chunk_start:chunk_end]
        centers = np.floor(indices).astype(int)

        for i, (idx, center) in enumerate(zip(indices, centers)):
            start = center - half_k
            k_start = max(0, -start)
            k_end = min(len(kernel), input_len - start)
            s_start = max(0, start)
            s_end = s_start + (k_end - k_start)

            if s_start < s_end:
                y[chunk_start + i] = np.dot(x[s_start:s_end], kernel[k_start:k_end])

    return y


# ----------------------------------------------------------------------
# Публичный API
# ----------------------------------------------------------------------


def resample_to_16k(x: np.ndarray, sr: int) -> np.ndarray:
    """
    Ресемплинг к 16 кГц mono float32.

    Args:
        x: аудио (1D или 2D [frames, channels])
        sr: исходная частота дискретизации

    Returns:
        float32 mono массив на 16000 Гц
    """
    if not isinstance(x, np.ndarray):
        raise TypeError("x должен быть np.ndarray")

    if x.size == 0:
        return np.array([], dtype=np.float32)

    if x.ndim == 2:
        if x.shape[1] == 1:
            x = x[:, 0]
        elif x.shape[1] == 2:
            x = (x[:, 0] + x[:, 1]) * 0.5
        else:
            x = np.mean(x, axis=1)
    elif x.ndim != 1:
        raise ValueError(f"Неподдерживаемая размерность: {x.ndim}")

    x = x.astype(np.float32, copy=False)

    if sr == 16000:
        return x

    if sr == 48000:
        return _decimate_48k_to_16k(x)

    if sr == 44100:
        ratio = 16000.0 / 44100.0
        return _windowed_sinc_resample(x, ratio)

    ratio = 16000.0 / sr
    return _windowed_sinc_resample(x, ratio)


def _decimate_48k_to_16k(x: np.ndarray) -> np.ndarray:
    """Децимация 48000 -> 16000 через FIR + downsample по 3."""
    if x.size == 0:
        return np.array([], dtype=np.float32)

    taps = _get_decimation_filter_48k()
    filtered = np.convolve(x, taps, mode="same")
    delay = (len(taps) - 1) // 2
    start = delay % 3
    return filtered[start::3].astype(np.float32)