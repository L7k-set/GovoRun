"""Локальный пакет Windows-specific утилит GovoRun.

Название `winplat` выбрано намеренно: пакет НЕ должен затенять stdlib-модуль
`platform`, который используется сторонними библиотеками (sounddevice,
numpy.testing) при импорте, до любой инициализации приложения.
"""
from __future__ import annotations
