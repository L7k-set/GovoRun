"""Типизированные ошибки GovoRun с сообщениями для пользователя."""
from __future__ import annotations

from core.paths import PRODUCT_NAME


class AppError(Exception):
    """Базовое исключение: detail — для лога, user_message — для интерфейса."""

    default_user_message = "Не удалось выполнить действие. Повторите попытку."

    def __init__(self, detail: str = "", user_message: str | None = None) -> None:
        self.detail = detail
        self.user_message = user_message or self.default_user_message
        super().__init__(detail or self.user_message)


class ConfigError(AppError):
    default_user_message = (
        f"Не удалось прочитать настройки. {PRODUCT_NAME} работает "
        "с настройками по умолчанию."
    )


class ModelError(AppError):
    default_user_message = (
        "Не удалось загрузить модель. Проверьте папку models рядом с программой."
    )


class AudioError(AppError):
    default_user_message = (
        "Не удалось открыть микрофон. Проверьте, что он подключён и разрешён "
        "в «Параметры → Конфиденциальность → Микрофон»."
    )


class HotkeyError(AppError):
    default_user_message = (
        "Не удалось зарегистрировать горячую клавишу. "
        "Проверьте раздел «Горячие клавиши» в настройках."
    )


class InjectionError(AppError):
    default_user_message = (
        "Не удалось вставить текст. Скопируйте его вручную из консоли (TEXT:)."
    )


class EngineError(AppError):
    default_user_message = "Ошибка распознавания. Попробуйте повторить диктовку."


class MutedMicError(AppError):
    default_user_message = (
        "Микрофон молчит. Проверьте, что он не выключен и разрешён"
    )
