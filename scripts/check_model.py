#!/usr/bin/env python3
"""Проверка целостности файлов модели GigaAM v3 RNNT (только stdlib).

Читаются только размеры файлов и их SHA256. Содержимое модели не выводится
и никуда не отправляется; onnxruntime и сетевые модули не импортируются.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path

CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class FileSpec:
    """Ожидаемые размер и SHA256 одного файла модели."""

    size: int
    sha256: str


# Источник значений: официальный ONNX-экспорт GigaAM v3 RNNT int8
# (huggingface.co/istupakov/gigaam-v3-onnx, 5 файлов).
MANIFEST: dict[str, FileSpec] = {
    "v3_e2e_rnnt.yaml": FileSpec(
        1041, "d23270a1f327e365ebc4554b7ceee69ac12898e21092c18085151516aa58f91b"
    ),
    "v3_e2e_rnnt_encoder.onnx": FileSpec(
        224570477, "4e0e076a6076cd110277e529b8ac8f32cd5297f7fbebad5341ae8ddb7d00817b"
    ),
    "v3_e2e_rnnt_decoder.onnx": FileSpec(
        1159170, "89014e134865615b91e037157e46e389b1271e6072460efc010ea08e61e23146"
    ),
    "v3_e2e_rnnt_joint.onnx": FileSpec(
        687791, "ade116563dbf66e503b0994efab6b5861412743e52bf31c39fc3fffa3783d5d1"
    ),
    "v3_e2e_rnnt_tokenizer.model": FileSpec(
        255336, "828c12c991019eef952a960661f25a92d6ad279591e2ea466b4aeddf1d20a18a"
    ),
}


@dataclass(frozen=True)
class FileCheck:
    """Результат проверки одного файла."""

    name: str
    expected: FileSpec
    exists: bool = False
    size: int | None = None
    sha256: str | None = None

    @property
    def size_ok(self) -> bool:
        return self.exists and self.size is not None and self.size > 0 and self.size == self.expected.size

    @property
    def hash_ok(self) -> bool | None:
        """None — хэш не считался (quick или размер уже не совпал)."""
        if not self.size_ok or self.sha256 is None:
            return None
        return self.sha256 == self.expected.sha256

    @property
    def passed(self) -> bool:
        return self.size_ok and self.hash_ok is not False

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "exists": self.exists,
            "size": self.size,
            "expected_size": self.expected.size,
            "sha256": self.sha256,
            "expected_sha256": self.expected.sha256,
            "status": "ok" if self.passed else "FAIL",
        }


@dataclass(frozen=True)
class CheckResult:
    """Сводка проверки каталога модели."""

    model_dir: Path
    quick: bool
    files: tuple[FileCheck, ...]
    dir_error: str | None = None

    @property
    def ok(self) -> bool:
        return self.dir_error is None and all(item.passed for item in self.files)

    @property
    def total(self) -> int:
        return len(self.files)

    @property
    def passed_count(self) -> int:
        return sum(1 for item in self.files if item.passed)

    def errors(self) -> list[str]:
        lines: list[str] = []
        if self.dir_error:
            lines.append(self.dir_error)
        for item in self.files:
            if item.passed:
                continue
            if not item.exists:
                lines.append(f"MISSING {item.name}: expected {item.expected.size} bytes")
            elif not item.size_ok:
                lines.append(
                    f"SIZE {item.name}: expected {item.expected.size}, actual {item.size}"
                )
            elif item.hash_ok is False:
                lines.append(
                    f"SHA256 {item.name}: expected {item.expected.sha256}, "
                    f"actual {item.sha256}"
                )
        return lines

    def render(self) -> str:
        if self.ok:
            mode = "sizes only (quick)" if self.quick else "sha256 verified"
            return f"OK {self.passed_count}/{self.total} files, {mode}, {self.model_dir}"
        lines = [f"FAIL {self.passed_count}/{self.total} files, {self.model_dir}"]
        lines.extend(f"  {error}" for error in self.errors())
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "model_dir": str(self.model_dir),
            "quick": self.quick,
            "ok": self.ok,
            "checked": self.total,
            "passed": self.passed_count,
            "errors": self.errors(),
            "files": [item.to_dict() for item in self.files],
        }


def sha256_file(path: Path) -> str:
    """SHA256 блочным чтением: модель целиком в память не загружается."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_model(
    model_dir: Path, manifest=MANIFEST, *, quick: bool = False
) -> CheckResult:
    """Проверить наличие, размеры и (кроме quick) хэши файлов модели."""
    directory = Path(model_dir)
    dir_error: str | None = None
    if not directory.is_dir():
        dir_error = f"model directory does not exist: {directory}"
    else:
        try:
            if not any(directory.iterdir()):
                dir_error = f"model directory is empty: {directory}"
        except OSError as exc:
            dir_error = f"cannot read model directory: {directory} ({exc})"

    checks: list[FileCheck] = []
    for name, expected in manifest.items():
        path = directory / name
        exists = path.is_file()
        size: int | None = None
        digest: str | None = None
        if exists:
            size = path.stat().st_size
            if not quick and size == expected.size and size > 0:
                digest = sha256_file(path)
        checks.append(FileCheck(name, expected, exists, size, digest))

    return CheckResult(directory, quick, tuple(checks), dir_error)


def default_model_dir() -> Path:
    """Путь по умолчанию из core.paths, с запасным legacy-вариантом."""
    root = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(root))
    try:
        from core.paths import model_dir

        return model_dir()
    except Exception:  # noqa: BLE001 - чекер должен работать и без core
        return root / "model" / "gigaam-v3-onnx-int8"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Проверка целостности файлов модели GigaAM v3 RNNT."
    )
    parser.add_argument(
        "--model-dir", type=Path, default=None, help="каталог модели (по умолчанию paths.model_dir())"
    )
    parser.add_argument(
        "--quick", action="store_true", help="только наличие и размеры, без SHA256"
    )
    parser.add_argument("--json", action="store_true", help="машиночитаемый вывод JSON")
    args = parser.parse_args(argv)

    model_dir = args.model_dir if args.model_dir is not None else default_model_dir()
    try:
        result = check_model(model_dir, quick=args.quick)
    except OSError as exc:
        print(f"FAIL cannot check model: {model_dir}: {exc}")
        return 1

    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(result.render())
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
