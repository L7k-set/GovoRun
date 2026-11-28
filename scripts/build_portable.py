#!/usr/bin/env python3
"""Сборка portable-версии GovoRun.

Копирует dist/GovoRun → dist/GovoRun-portable, создаёт portable.flag и
PORTABLE.txt, упаковывает в zip. Модель (models/) НЕ копируется — она кладётся
пользователем отдельно.
"""
from __future__ import annotations

import shutil
import sys
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = PROJECT_ROOT / "dist"
SOURCE_DIR = DIST_DIR / "GovoRun"
TARGET_DIR = DIST_DIR / "GovoRun-portable"
ZIP_PATH = DIST_DIR / "GovoRun-portable.zip"

LEGAL_FILES = (
    "README.md",
    "LICENSE",
    "THIRD_PARTY_NOTICES.txt",
    "PRIVACY.md",
    "DISCLAIMER.md",
    "BETA_TERMS.md",
    "TRADEMARKS.md",
    "SOURCE_OFFER.txt",
)

PORTABLE_TXT_CONTENT = """GovoRun Portable
=================

Эта версия предназначена для запуска с флешки или любого переносного носителя.

Структура папок (создаются автоматически при первом запуске):
  GovoRun.exe              — исполняемый файл
  portable.flag             — этот файл включает portable-режим (НЕ УДАЛЯТЬ)
  _internal/                — внутренние библиотеки PyInstaller (НЕ ТРОГАТЬ)
  config.json               — пользовательские настройки (создаётся авто)
  history.jsonl             — история распознаваний (создаётся авто)
  logs/                     — логи приложения (создаётся авто)
  dictionary.default.json   — безопасные замены терминов; можно открыть в Блокноте
  models/                   — модель GigaAM v3 ONNX INT8 уже в архиве
  LICENSE                   — MIT License
  THIRD_PARTY_NOTICES.txt   — сторонние компоненты
  DISCLAIMER.md             — отказ от ответственности
  PRIVACY.md                — приватность
  licenses/                 — полные тексты лицензий

Модель:
  Архив уже содержит models/gigaam-v3-onnx-int8/.
  Ничего скачивать и распаковывать отдельно не нужно.

Важные ограничения:
  • Если папка с программой только для чтения (защита от записи, CD/DVD,
    сетевая шара без прав записи), конфиг, история и логи будут перенаправлены
    в %LOCALAPPDATA%\\GovoRun\\. В консоли/логах появится предупреждение.
  • Антивирус может заблокировать запуск неподписанного exe — добавьте
    исключение для папки с программой.
  • Windows SmartScreen может ругаться на первый запуск — «Подробнее» →
    «Выполнить в любом случае».
  • Не переименовывайте и не удаляйте portable.flag — без него программа
    переключится в установленный режим и будет хранить данные в %APPDATA%.

Сборка: scripts/build_portable.py
"""


def build_portable(source: Path, target: Path) -> Path:
    """Собрать portable-версию: копирует файлы, создаёт флаги, возвращает путь к zip."""
    if not source.is_dir():
        raise FileNotFoundError(f"Исходная папка не найдена: {source}")

    # Удалить целевую папку, если есть
    if target.exists():
        shutil.rmtree(target)

    # Копировать всё, включая models/: теперь архив самодостаточный.
    shutil.copytree(source, target)

    # Словарь лежит рядом с exe, чтобы его можно было открыть и отредактировать.
    # В _internal он остаётся fallback для installed/урезанных сборок.
    default_dictionary = PROJECT_ROOT / "dictionary.default.json"
    if default_dictionary.is_file():
        shutil.copy2(default_dictionary, target / "dictionary.default.json")

    # Legal files must be visible at the archive root, not only in _internal.
    for name in LEGAL_FILES:
        legal = PROJECT_ROOT / name
        if legal.is_file():
            shutil.copy2(legal, target / name)
    licenses = PROJECT_ROOT / "licenses"
    if licenses.is_dir():
        shutil.copytree(licenses, target / "licenses", dirs_exist_ok=True)

    # Создать portable.flag (пустой файл — признак portable-режима)
    (target / "portable.flag").write_text("", encoding="utf-8")

    # Создать PORTABLE.txt с инструкцией
    (target / "PORTABLE.txt").write_text(PORTABLE_TXT_CONTENT, encoding="utf-8")

    # Создать zip-архив
    zip_path = target.with_suffix(".zip")
    if zip_path.exists():
        zip_path.unlink()

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file in target.rglob("*"):
            if file.is_file():
                arcname = file.relative_to(target.parent).as_posix()
                info = zipfile.ZipInfo(arcname, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o100644 << 16
                with file.open("rb") as source, zf.open(info, "w") as destination:
                    shutil.copyfileobj(source, destination)

    return zip_path


def main() -> int:
    print(f"Источник: {SOURCE_DIR}")
    print(f"Цель:     {TARGET_DIR}")
    print(f"Zip:      {ZIP_PATH}")

    try:
        zip_path = build_portable(SOURCE_DIR, TARGET_DIR)
    except Exception as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return 1

    # Проверки
    flag = TARGET_DIR / "portable.flag"
    txt = TARGET_DIR / "PORTABLE.txt"
    exe = TARGET_DIR / "GovoRun.exe"
    internal = TARGET_DIR / "_internal"
    models = TARGET_DIR / "models"
    dictionary = TARGET_DIR / "dictionary.default.json"
    legal_ok = all((TARGET_DIR / name).is_file() for name in LEGAL_FILES)
    licenses_ok = (TARGET_DIR / "licenses" / "LGPL-3.0-pystray.txt").is_file()

    ok = True
    if not flag.is_file():
        print("ОШИБКА: portable.flag не создан", file=sys.stderr)
        ok = False
    if not dictionary.is_file():
        print("ОШИБКА: dictionary.default.json не скопирован", file=sys.stderr)
        ok = False
    if not legal_ok or not licenses_ok:
        print("ОШИБКА: legal-файлы GovoRun не скопированы", file=sys.stderr)
        ok = False
    if not txt.is_file():
        print("ОШИБКА: PORTABLE.txt не создан", file=sys.stderr)
        ok = False
    if not exe.is_file():
        print("ОШИБКА: GovoRun.exe не скопирован", file=sys.stderr)
        ok = False
    if not internal.is_dir():
        print("ОШИБКА: _internal/ не скопирован", file=sys.stderr)
        ok = False
    if not models.is_dir():
        print("ОШИБКА: models/ не скопирован", file=sys.stderr)
        ok = False
    elif not (models / "gigaam-v3-onnx-int8" / "v3_e2e_rnnt.yaml").is_file():
        print("ОШИБКА: в models/ нет gigaam-v3-onnx-int8/v3_e2e_rnnt.yaml", file=sys.stderr)
        ok = False
    if not zip_path.is_file():
        print("ОШИБКА: zip-архив не создан", file=sys.stderr)
        ok = False

    # Проверить содержимое zip
    if ok:
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
        expected_in_zip = {
            "GovoRun-portable/GovoRun.exe",
            "GovoRun-portable/portable.flag",
            "GovoRun-portable/PORTABLE.txt",
            "GovoRun-portable/dictionary.default.json",
            "GovoRun-portable/LICENSE",
            "GovoRun-portable/DISCLAIMER.md",
            "GovoRun-portable/licenses/LGPL-3.0-pystray.txt",
        }
        missing = expected_in_zip - names
        if missing:
            print(f"ОШИБКА: в zip отсутствуют файлы: {missing}", file=sys.stderr)
            ok = False
        if not any(n.startswith("GovoRun-portable/models/") for n in names):
            print("ОШИБКА: в zip отсутствует models/", file=sys.stderr)
            ok = False

    if ok:
        size_mb = zip_path.stat().st_size / (1024 * 1024)
        print(f"ГОТОВО: {zip_path} ({size_mb:.1f} МБ)")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())