"""Пути GovoRun: installed/portable, логи и поиск папки модели."""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

PRODUCT_NAME = "GovoRun"
MODEL_FOLDER = "gigaam-v3-onnx-int8"
MODEL_BASENAME = "v3_e2e_rnnt"

logger = logging.getLogger(__name__)


def app_dir() -> Path:
    """Папка exe в сборке или корень проекта в dev-режиме."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


APP_DIR = app_dir()


def portable_mode() -> bool:
    """Portable включается файлом portable.flag рядом с exe."""
    return (APP_DIR / "portable.flag").is_file()


def _fallback_appdata() -> Path:
    """Возвращает %LOCALAPPDATA%/GovoRun как fallback для portable read-only."""
    localappdata = os.environ.get("LOCALAPPDATA") or str(
        Path.home() / "AppData" / "Local"
    )
    return Path(localappdata) / PRODUCT_NAME


def data_dir() -> Path:
    """Installed — %APPDATA%/GovoRun, portable — папка приложения."""
    if portable_mode():
        if os.access(APP_DIR, os.W_OK):
            return APP_DIR
        fallback = _fallback_appdata()
        logger.warning(
            "portable_data_fallback app_dir=%s not writable, using %s",
            APP_DIR,
            fallback,
        )
        return fallback
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / PRODUCT_NAME


DATA_DIR = data_dir()


def log_dir() -> Path:
    """Логи рядом с приложением; при отсутствии прав — %LOCALAPPDATA%."""
    candidate = APP_DIR / "logs"
    if os.access(APP_DIR, os.W_OK):
        return candidate
    fallback = _fallback_appdata() / "logs"
    if portable_mode():
        logger.warning(
            "portable_log_fallback app_dir=%s not writable, using %s",
            APP_DIR,
            fallback,
        )
    return fallback


LOG_DIR = log_dir()


def model_dir() -> Path:
    """env → models/ → legacy model/. Папки на этапе 0 не перемещаются."""
    explicit = os.environ.get("GOVORUN_MODEL_DIR")
    if explicit:
        return Path(explicit)
    if portable_mode():
        # portable: только APP_DIR/models (и legacy model/ для совместимости)
        for candidate in (
            APP_DIR / "models" / MODEL_FOLDER,
            APP_DIR / "model" / MODEL_FOLDER,
        ):
            if (candidate / f"{MODEL_BASENAME}.yaml").is_file():
                return candidate
        return APP_DIR / "models" / MODEL_FOLDER
    # installed: env → models/ → legacy model/
    for candidate in (
        APP_DIR / "models" / MODEL_FOLDER,
        APP_DIR / "model" / MODEL_FOLDER,
    ):
        if (candidate / f"{MODEL_BASENAME}.yaml").is_file():
            return candidate
    return APP_DIR / "models" / MODEL_FOLDER


MODEL_DIR = model_dir()


def config_path() -> Path:
    """Пользовательский конфиг: portable → APP_DIR, installed → %APPDATA%."""
    return data_dir() / "config.json"


def history_path() -> Path:
    """История: portable → APP_DIR, installed → %APPDATA%."""
    return data_dir() / "history.jsonl"


def default_config_path() -> Path:
    """Шаблон схемы v1: рядом с exe; в onedir — внутри frozen-бандла."""
    local = APP_DIR / "config.default.json"
    # В dev-режиме и при наличии файла рядом с exe поведение не меняется.
    if local.is_file() or not getattr(sys, "frozen", False):
        return local
    # PyInstaller onedir кладёт datas в _internal, а не рядом с exe.
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        bundled = Path(bundle) / "config.default.json"
        if bundled.is_file():
            return bundled
    return local


def resource_path(name: str) -> Path:
    """Найти bundled-resource: сначала _internal, затем папка exe/проекта."""
    relative = Path(name)
    candidates: list[Path] = [APP_DIR / relative]
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        candidates.append(Path(bundle) / relative)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def resolve_dictionary_path(value: str | Path | None) -> Path | None:
    """Разрешить путь словаря: абсолютный как есть, относительный — от ресурса."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    expanded = Path(os.path.expandvars(os.path.expanduser(raw)))
    if expanded.is_absolute():
        return expanded
    return resource_path(str(expanded))


def ensure_dirs() -> tuple[Path, Path]:
    """Создать каталоги данных и логов; вернуть их пути."""
    data = data_dir()
    logs = log_dir()
    data.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    return data, logs
