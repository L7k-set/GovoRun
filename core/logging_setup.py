"""Логирование GovoRun: ротация, перехват падений, только метрики в API."""
from __future__ import annotations

import faulthandler
import logging
import logging.handlers
import re
import sys
import tempfile
import threading
from pathlib import Path

from core import paths

logger = logging.getLogger(__name__)

LOG_FILENAME = "app.log"
MAX_BYTES = 5 * 1024 * 1024
BACKUP_COUNT = 3
FAULT_LOG_FILENAME = "faulthandler.log"
MAX_FAULT_BYTES = 1 * 1024 * 1024
FAULT_BACKUP_COUNT = 1
_LOG_FORMAT = "%(asctime)s %(levelname)-5s [%(threadName)s] %(message)s"

_SAFE_VALUE = re.compile(r"^[A-Za-z0-9_.:,\-]*$")
_PII_PATTERNS = (
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    re.compile(r"(?:\+7|8)[\s\-()]?\d{3}[\s\-()]?\d{3}[\s\-()]?\d{2}[\s\-()]?\d{2}"),
    re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"),
)
_USER_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\Users\\[^\\\s]+|/Users/[^/\s]+|/home/[^/\s]+)"
)

_initialized = False
_handler: logging.Handler | None = None
_fault_file = None
_log_path: Path | None = None
_previous_excepthook = None
_previous_thread_excepthook = None


def _redact(text: str) -> str:
    """Вырезает PII и домашние каталоги из уже отформатированной строки."""
    for pattern in _PII_PATTERNS:
        text = pattern.sub("[redacted]", text)
    return _USER_PATH_RE.sub("<home>", text)


class _PathScrubbingFormatter(logging.Formatter):
    """Применяет санитизацию и к сообщению, и к тексту исключения."""

    def format(self, record: logging.LogRecord) -> str:
        return _redact(super().format(record))


class _SanitizeFilter(logging.Filter):
    """Страховка от PII, случайно переданной в текст сообщения."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = message
        for pattern in _PII_PATTERNS:
            redacted = pattern.sub("[redacted]", redacted)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


def _safe_metric(value: object) -> str:
    """Оставляет только безопасные символы; длинный/кириллический текст отбрасывает."""
    text = str(value)
    if len(text) > 64 or not _SAFE_VALUE.fullmatch(text):
        return "unspecified"
    return text


def _resolve_log_path() -> Path:
    """Основной каталог логов; при недоступности — %TEMP%."""
    try:
        target = paths.log_dir()
        target.mkdir(parents=True, exist_ok=True)
        return target / LOG_FILENAME
    except OSError as exc:
        logger.warning(
            "log_dir_unavailable error=%s", type(exc).__name__, exc_info=False
        )
        fallback = Path(tempfile.gettempdir()) / paths.PRODUCT_NAME / "logs"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback / LOG_FILENAME


def _rotate_fault_log(path: Path) -> None:
    """Ограничить faulthandler.log: старый файл уходит в .1 при старте.

    faulthandler пишет напрямую в файловый дескриптор и не умеет
    RotatingFileHandler. Поэтому ротация выполняется перед открытием:
    файл не растёт от запуска к запуску, а один предыдущий crash-лог
    сохраняется для диагностики.
    """
    try:
        if not path.is_file() or path.stat().st_size <= MAX_FAULT_BYTES:
            return
        backup = path.with_name(f"{path.name}.1")
        if backup.exists():
            backup.unlink()
        path.replace(backup)
    except OSError as exc:
        logger.warning("faulthandler_rotate_failed error=%s", type(exc).__name__)


def _excepthook(exc_type, exc, tb) -> None:
    logger.critical("unhandled_exception", exc_info=(exc_type, exc, tb))
    if _previous_excepthook is not None:
        try:
            _previous_excepthook(exc_type, exc, tb)
        except OSError:
            pass


def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
    logger.error(
        "thread_exception thread=%s",
        _safe_metric(args.thread.name),
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )


def init_logging(level: str = "INFO") -> Path:
    """Инициализировать файловый лог и ловушки падений; вернуть путь к файлу."""
    global _initialized, _handler, _fault_file, _log_path
    global _previous_excepthook, _previous_thread_excepthook

    if _initialized:
        return _log_path or _resolve_log_path()

    target = _resolve_log_path()
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    handler = logging.handlers.RotatingFileHandler(
        target, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8"
    )
    handler.setFormatter(_PathScrubbingFormatter(_LOG_FORMAT))
    handler.addFilter(_SanitizeFilter())
    root.addHandler(handler)

    logging.captureWarnings(True)
    fault_path = target.parent / FAULT_LOG_FILENAME
    try:
        _rotate_fault_log(fault_path)
        _fault_file = fault_path.open("ab", buffering=0)
        faulthandler.enable(file=_fault_file)
    except (OSError, RuntimeError) as exc:
        logger.warning("faulthandler_unavailable error=%s", type(exc).__name__)

    _previous_excepthook = sys.excepthook
    _previous_thread_excepthook = threading.excepthook
    sys.excepthook = _excepthook
    threading.excepthook = _thread_excepthook

    _handler = handler
    _log_path = target
    _initialized = True
    logger.info("logging_started")
    return target


def log_dictation(
    *,
    stage: str,
    audio_seconds: float = 0.0,
    chunks: int = 0,
    decode_seconds: float = 0.0,
    rtf: float | None = None,
    mode: str = "",
    result: str = "",
    error_code: str = "",
) -> None:
    """Только метрики и коды. Текстового параметра нет по контракту."""
    logger.info(
        "dictation_%s audio_s=%.3f chunks=%d decode_s=%.3f rtf=%s "
        "mode=%s result=%s error=%s",
        _safe_metric(stage),
        max(0.0, float(audio_seconds)),
        max(0, int(chunks)),
        max(0.0, float(decode_seconds)),
        "unspecified" if rtf is None else round(float(rtf), 4),
        _safe_metric(mode),
        _safe_metric(result),
        _safe_metric(error_code),
    )


def shutdown_logging() -> None:
    """Закрыть созданный обработчик и вернуть перехватчики."""
    global _initialized, _handler, _fault_file, _log_path
    global _previous_excepthook, _previous_thread_excepthook

    if _previous_excepthook is not None:
        sys.excepthook = _previous_excepthook
    if _previous_thread_excepthook is not None:
        threading.excepthook = _previous_thread_excepthook
    if _handler is not None:
        logging.getLogger().removeHandler(_handler)
        _handler.close()
    if _fault_file is not None:
        faulthandler.disable()
        _fault_file.close()
    _initialized = False
    _handler = None
    _fault_file = None
    _log_path = None
    _previous_excepthook = None
    _previous_thread_excepthook = None
