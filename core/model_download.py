"""Явная загрузка официальной int8-модели GigaAM v3 RNNT.

Сеть используется ТОЛЬКО внутри download_model() и только после явного
вызова из UI. Модуль не импортирует сетевые библиотеки на верхнем уровне:
страж безопасности приложения разрешает ленивый urllib только здесь.

Файлы качаются в ``*.part``, проверяются по размеру и SHA256 и только потом
переименовываются в целевое имя. Отмена и любая ошибка удаляют ``*.part``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable

from core import paths

logger = logging.getLogger(__name__)

CHUNK_SIZE = 1024 * 1024
REQUEST_TIMEOUT = 60
TOKENIZER_TARGET = "v3_e2e_rnnt_tokenizer.model"


class ModelDownloadError(RuntimeError):
    """Ошибка манифеста или загрузки; сообщение не содержит URL и путей."""


class ModelDownloadCancelled(ModelDownloadError):
    """Загрузка отменена пользователем."""

    def __init__(self) -> None:
        super().__init__("download cancelled")


def _default_opener(url: str, timeout: float = REQUEST_TIMEOUT) -> Any:
    """Ленивый urllib: импорт происходит только при реальной загрузке."""
    import urllib.request

    return urllib.request.urlopen(url, timeout=timeout)


def manifest_path() -> Path:
    """Манифест рядом с исходниками или внутри frozen-бандла."""
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        candidate = Path(bundle) / "models" / "manifest.json"
        if candidate.is_file():
            return candidate
    return paths.APP_DIR / "models" / "manifest.json"


def load_manifest(path: Path | str | None = None) -> dict:
    """Прочитать JSON-манифест; ошибки — тип, без содержимого и пути."""
    target = Path(path) if path is not None else manifest_path()
    try:
        with target.open(encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("model_manifest_read_failed error=%s", type(exc).__name__)
        raise ModelDownloadError("cannot read model manifest") from None
    if not isinstance(data, dict):
        raise ModelDownloadError("manifest must be a JSON object")
    return data


def validate_manifest(manifest: Any) -> dict:
    """Проверить структуру, HTTPS и CONTROLLED-набор; вернуть нормализованный вид."""
    if isinstance(manifest, (str, Path)):
        manifest = load_manifest(manifest)
    if not isinstance(manifest, dict):
        raise ModelDownloadError("manifest must be a JSON object")

    model = manifest.get("model")
    version = manifest.get("version")
    files = manifest.get("files")
    if not isinstance(model, str) or not model or not isinstance(version, str) or not version:
        raise ModelDownloadError("manifest needs model and version")
    if not isinstance(files, list) or not files:
        raise ModelDownloadError("manifest needs a non-empty files list")

    names = [item.get("name", "") for item in files if isinstance(item, dict)]
    joined = f"{model} {' '.join(str(name) for name in names)}".casefold()
    if ("ctc" in joined or "vocab" in joined) and "rnnt" not in joined:
        raise ModelDownloadError(
            "CTC/vocab-манифест не поддерживается: нужен RNNT-набор GigaAM v3 e2e."
        )

    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in files:
        if not isinstance(item, dict):
            raise ModelDownloadError("invalid file entry")
        name = str(item.get("name", ""))
        url = item.get("url")
        size = item.get("size")
        digest = str(item.get("sha256", "")).casefold()
        if not name or name in (".", "..") or "/" in name or "\\" in name:
            raise ModelDownloadError("invalid file name")
        if name in seen:
            raise ModelDownloadError("duplicate file name")
        seen.add(name)
        if not isinstance(url, str) or not url.startswith("https://"):
            raise ModelDownloadError("only https download URLs are allowed")
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            raise ModelDownloadError("invalid file size")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ModelDownloadError("invalid sha256")
        basename = url.rsplit("/", 1)[-1].split("?", 1)[0]
        target = TOKENIZER_TARGET if "tokenizer" in name.casefold() or basename == "tokenizer.model" else name
        normalized.append(
            {
                "name": name,
                "target": target,
                "url": url,
                "size": size,
                "sha256": digest,
            }
        )
    return {
        "model": model,
        "version": version,
        "files": normalized,
        "total_size": sum(item["size"] for item in normalized),
    }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_ok(path: Path, spec: dict[str, Any]) -> bool:
    if not path.is_file() or path.stat().st_size != spec["size"]:
        return False
    try:
        return _sha256(path) == spec["sha256"]
    except OSError:
        return False


def download_model(
    dest_dir: Path,
    manifest: Any,
    progress: Callable[[int, int, str], None] | None = None,
    cancel: Callable[[], bool] | None = None,
    opener: Callable[..., Any] | None = None,
) -> Path:
    """Скачать комплект в `dest_dir`; вернуть каталог. Без фонового автозапуска.

    `progress(done, total, name)` вызывается после каждого чанка; `cancel()`
    возвращает True для остановки. Ни URL, ни содержимое не логируются.
    """
    manifest = validate_manifest(manifest)
    directory = Path(dest_dir)
    directory.mkdir(parents=True, exist_ok=True)
    if opener is None:
        opener = _default_opener

    total = int(manifest["total_size"])
    done = 0
    for spec in manifest["files"]:
        name = str(spec["name"])
        target = directory / str(spec["target"])
        part = directory / (str(spec["target"]) + ".part")
        if _file_ok(target, spec):
            # Существующий корректный файл не трогаем: так уже установленная
            # модель не перезаписывается без необходимости.
            done += int(spec["size"])
            if progress is not None:
                progress(done, total, name)
            continue
        if part.exists():
            try:
                part.unlink()
            except OSError as exc:
                logger.warning("model_part_cleanup_failed error=%s", type(exc).__name__)
                raise ModelDownloadError("cannot remove stale part file") from None

        logger.debug("model_download_start file=%s", str(spec["target"]))
        digest = hashlib.sha256()
        written = 0
        response = None
        try:
            try:
                response = opener(spec["url"], timeout=REQUEST_TIMEOUT)
                headers = getattr(response, "headers", None) or {}
                declared = headers.get("Content-Length") if hasattr(headers, "get") else None
                if declared is not None and int(declared) != int(spec["size"]):
                    raise ModelDownloadError("remote size mismatch")
                with part.open("wb") as stream:
                    while True:
                        if cancel is not None and cancel():
                            raise ModelDownloadCancelled()
                        chunk = response.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        stream.write(chunk)
                        digest.update(chunk)
                        written += len(chunk)
                        if progress is not None:
                            progress(done + written, total, name)
                    stream.flush()
                    os.fsync(stream.fileno())
            except ModelDownloadError:
                raise
            except (OSError, ValueError) as exc:
                logger.warning("model_download_failed error=%s", type(exc).__name__)
                raise ModelDownloadError("download failed") from None
            finally:
                if response is not None and hasattr(response, "close"):
                    try:
                        response.close()
                    except OSError:
                        pass

            if written != int(spec["size"]):
                raise ModelDownloadError("size mismatch after download")
            if digest.hexdigest() != spec["sha256"]:
                raise ModelDownloadError("sha256 mismatch after download")
            try:
                os.replace(part, target)
            except OSError as exc:
                logger.warning("model_finalize_failed error=%s", type(exc).__name__)
                raise ModelDownloadError("cannot finalize downloaded file") from None
        finally:
            if part.exists():
                try:
                    part.unlink()
                except OSError:
                    logger.warning("model_part_cleanup_failed error=OSError")
        done += written

    return directory
