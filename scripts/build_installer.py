#!/usr/bin/env python3
"""Собрать per-user Inno Setup установщик GovoRun из dist/GovoRun."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
APP = DIST / "GovoRun"
ISS = ROOT / "installer" / "GovoRun.iss"
LICENSE_OUT = ROOT / "build" / "installer-license.txt"
SETUP_NAME = "GovoRun-Setup-x64-0.1.0.exe"
SETUP = DIST / SETUP_NAME
ZIP = DIST / "GovoRun-portable.zip"
MODEL = APP / "models" / "gigaam-v3-onnx-int8"

LEGAL = (
    "README.md",
    "LICENSE",
    "THIRD_PARTY_NOTICES.txt",
    "PRIVACY.md",
    "DISCLAIMER.md",
    "BETA_TERMS.md",
    "TRADEMARKS.md",
    "SOURCE_OFFER.txt",
)
STAGED = LEGAL + ("config.default.json", "dictionary.default.json")
FORBIDDEN = ("portable.flag", "config.json", "history.jsonl", "logs")


def fail(message: str) -> None:
    print(f"FAIL: {message}", file=sys.stderr)
    raise SystemExit(1)


def stage_legal() -> None:
    """Положить legal-файлы и шаблоны в корень установки, не только в _internal."""
    APP.mkdir(parents=True, exist_ok=True)
    for name in STAGED:
        source = ROOT / name
        if source.is_file():
            shutil.copy2(source, APP / name)
    target = APP / "licenses"
    source = ROOT / "licenses"
    if source.is_dir():
        shutil.copytree(source, target, dirs_exist_ok=True)


def check_sources() -> None:
    if not (APP / "GovoRun.exe").is_file():
        fail(f"missing {APP / 'GovoRun.exe'}")
    for name in FORBIDDEN:
        if (APP / name).exists():
            fail(f"unexpected {name} in dist/GovoRun")
    for name in LEGAL:
        if not (APP / name).is_file():
            fail(f"missing legal file: {name}")
    if not (APP / "licenses").is_dir():
        fail("missing licenses directory")
    pystray = list((APP / "_internal" / "pystray").rglob("*.py"))
    if not pystray:
        fail("missing pystray source files in _internal/pystray")
    model_files = list(MODEL.glob("*")) if MODEL.is_dir() else []
    if len(model_files) < 5:
        fail(f"model directory is incomplete: {MODEL}")
    dictionary = APP / "dictionary.default.json"
    try:
        data = json.loads(dictionary.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        fail(f"dictionary.default.json is not valid JSON: {type(exc).__name__}")
    if not isinstance(data, (dict, list)):
        fail("dictionary.default.json must contain an object or list")


def run_model_check() -> None:
    command = [
        sys.executable,
        str(ROOT / "scripts" / "check_model.py"),
        "--model-dir",
        str(MODEL),
    ]
    result = subprocess.run(
        command,
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    output = (result.stdout + result.stderr).strip()
    if output:
        print(output)
    if result.returncode != 0:
        fail("model integrity check failed")


def strip_markdown(text: str) -> str:
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.rstrip()
        if re.match(r"^\s{0,3}#{1,6}\s+", stripped):
            stripped = re.sub(r"^\s{0,3}#{1,6}\s+", "", stripped)
        stripped = stripped.replace("**", "").replace("__", "")
        stripped = stripped.replace("`", "")
        stripped = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", stripped)
        lines.append(stripped)
    return "\n".join(lines).strip() + "\n"


def write_license() -> None:
    license_text = (ROOT / "LICENSE").read_text(encoding="utf-8").strip()
    disclaimer = strip_markdown((ROOT / "DISCLAIMER.md").read_text(encoding="utf-8"))
    content = (
        "GovoRun 0.1.0\n"
        "Лицензия MIT и отказ от ответственности\n\n"
        + license_text
        + "\n\n"
        + "=" * 72
        + "\n\n"
        + disclaimer
    )
    LICENSE_OUT.parent.mkdir(parents=True, exist_ok=True)
    LICENSE_OUT.write_text(content, encoding="utf-8-sig")


def find_iscc() -> Path:
    candidates = [
        os.environ.get("INNO_SETUP_ISCC", ""),
        str(Path.home() / "AppData/Local/Programs/Inno Setup 6/ISCC.exe"),
        r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        r"C:\Program Files\Inno Setup 6\ISCC.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    found = shutil.which("ISCC")
    if found:
        return Path(found)
    fail("ISCC.exe not found; install Inno Setup 6 or set INNO_SETUP_ISCC")


def build_setup() -> None:
    iscc = find_iscc()
    result = subprocess.run(
        [str(iscc), str(ISS)],
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    output = (result.stdout + result.stderr).strip()
    if output:
        print(output)
    if result.returncode != 0 or not SETUP.is_file():
        fail("Inno Setup build failed")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def write_checksums() -> None:
    lines = [
        f"{sha256(ZIP)}  {ZIP.name}",
        f"{sha256(SETUP)}  {SETUP.name}",
    ]
    (DIST / "SHA256SUMS.txt").write_text(
        "\n".join(lines) + "\n", encoding="ascii"
    )


def main() -> int:
    stage_legal()
    check_sources()
    write_license()
    run_model_check()
    build_setup()
    write_checksums()
    print(f"OK {SETUP}")
    print(f"SHA256 {sha256(SETUP)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
