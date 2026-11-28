"""Пайплайн постобработки: словарь → commands (T-3.2/3.2b) → филлеры → профиль.

Порядок зафиксирован. Словарь и commands опциональны (`None`/пусто — шаг
пропускается). Флаг терминальной отмены проходит через все шаги и доступен
в `process_result`; `process` остаётся str-обёрткой для совместимости.
Ошибки загрузки словаря не ломают приложение: работаем без словаря и пишем
warning. Текст не логируется.
"""
from __future__ import annotations

import logging
from typing import Callable, Iterable, Optional

from core.paths import resolve_dictionary_path
from postprocess.base import TextContext, format_for_profile
from postprocess.commands import CommandResult, apply_commands
from postprocess.dictionary import (
    CompiledDictionary,
    Entry,
    apply_dictionary,
    load_dictionary,
)
from postprocess.fillers import LEVELS, clean_filler

logger = logging.getLogger(__name__)

DEFAULT_FILLERS_LEVEL = "soft"
DEFAULT_PROFILE = "default"


class TextPipeline:
    """Собрать итоговый текст из результата STT."""

    def __init__(
        self,
        dictionary: Optional[Iterable[Entry]] = None,
        fillers_level: str = DEFAULT_FILLERS_LEVEL,
        profile: str = DEFAULT_PROFILE,
        commands: Optional[Callable[[str], "CommandResult | str"]] = None,
    ) -> None:
        self.dictionary = list(dictionary or [])
        cached = getattr(dictionary, "matcher", None)
        self._dictionary_matcher = (
            cached
            if isinstance(cached, CompiledDictionary)
            else CompiledDictionary(self.dictionary)
        )
        self.fillers_level = (
            fillers_level if fillers_level in LEVELS else DEFAULT_FILLERS_LEVEL
        )
        if fillers_level not in LEVELS:
            logger.warning("postprocess_fillers_level_invalid level=%s", fillers_level)
        self.profile = str(profile or DEFAULT_PROFILE)
        self.commands = commands

    @classmethod
    def from_config(cls, config: dict) -> "TextPipeline":
        """Собрать пайплайн из секции `text` конфига приложения."""
        text_cfg: dict = {}
        if isinstance(config, dict):
            candidate = config.get("text")
            if isinstance(candidate, dict):
                text_cfg = candidate

        entries: list[Entry] = []
        dictionary_source: object = []
        enabled = text_cfg.get("dictionary_enabled", True) is not False
        if not enabled:
            logger.info("dictionary_disabled")
        else:
            path = text_cfg.get("dictionary_path")
            if path:
                loaded = load_dictionary(resolve_dictionary_path(path))
                entries = list(loaded)
                dictionary_source = loaded
                if loaded.error:
                    logger.warning("postprocess_dictionary_unavailable")
            else:
                logger.debug("postprocess_dictionary_disabled")

        level = str(text_cfg.get("clean_fillers", DEFAULT_FILLERS_LEVEL))
        if level not in LEVELS:
            logger.warning("postprocess_fillers_level_invalid level=%s", level)
            level = DEFAULT_FILLERS_LEVEL

        commands = apply_commands if text_cfg.get("commands") is True else None
        return cls(
            dictionary=dictionary_source,
            fillers_level=level,
            profile=DEFAULT_PROFILE,
            commands=commands,
        )

    def process_result(
        self, text: str, ctx: TextContext | None = None
    ) -> CommandResult:
        """Прогнать текст по шагам и сохранить флаг отмены.

        Пустой/нестроковый вход — пустой результат без отмены. При
        `commands=None` отмены нет и текст обрабатывается как раньше.
        """
        if not isinstance(text, str) or not text:
            return CommandResult("")

        context = ctx if ctx is not None else TextContext(profile=self.profile)
        result = text
        cancelled = False

        if self.dictionary:
            result = apply_dictionary(result, self._dictionary_matcher)

        if self.commands is not None:
            try:
                outcome = self.commands(result)
            except Exception as exc:  # noqa: BLE001 — команды не ломают текст
                logger.warning(
                    "postprocess_commands_failed error=%s", type(exc).__name__
                )
            else:
                if isinstance(outcome, str):
                    result = outcome
                elif hasattr(outcome, "text"):
                    if isinstance(outcome.text, str):
                        result = outcome.text
                        cancelled = bool(getattr(outcome, "cancelled", False))
                    else:
                        logger.warning(
                            "postprocess_commands_non_text type=%s",
                            type(outcome.text).__name__,
                        )
                else:
                    logger.warning(
                        "postprocess_commands_non_text type=%s",
                        type(outcome).__name__,
                    )

        result = clean_filler(result, self.fillers_level)
        profile = context.profile or self.profile
        result = format_for_profile(result, profile)
        return CommandResult(result.strip(), cancelled=cancelled)

    def process(self, text: str, ctx: TextContext | None = None) -> str:
        """Str-обёртка над `process_result` (контракт PostProcessor)."""
        return self.process_result(text, ctx).text
