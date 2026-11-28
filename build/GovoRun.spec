# -*- mode: python ; coding: utf-8 -*-
"""GovoRun: onedir / windowed PyInstaller bundle.

Build from the project root:

    .venv-tk\\Scripts\\python.exe -m PyInstaller build\\GovoRun.spec --noconfirm

The model is intentionally NOT collected. Copy `models/` next to GovoRun.exe
after the build; core/paths.py looks there first.
"""
import os

from PyInstaller.utils.hooks import collect_all

# SPECPATH is injected by PyInstaller and points at this file's directory.
PROJECT_DIR = os.path.dirname(SPECPATH)  # noqa: F821

# PyInstaller marks some optional runtime pieces as dynamic imports; list them
# explicitly so the frozen archive always contains the whole UI/STT stack.
hiddenimports = [
    "onnxruntime",
    "sentencepiece",
    "PIL",
    "six",
    "sounddevice",
    "keyboard",
    "pyperclip",
    "yaml",
    "sv_ttk",
    "ui.wizard_ui",
    "ui.settings",
    "ui.wizard",
    "ui.model_download_dialog",
    "core.model_download",
    "scripts.check_model",
]

datas = [
    (os.path.join(PROJECT_DIR, "config.default.json"), "."),
    (os.path.join(PROJECT_DIR, "dictionary.default.json"), "."),
]
for legal_name in (
    "README.md",
    "LICENSE",
    "THIRD_PARTY_NOTICES.txt",
    "PRIVACY.md",
    "DISCLAIMER.md",
    "BETA_TERMS.md",
    "TRADEMARKS.md",
    "SOURCE_OFFER.txt",
):
    legal_path = os.path.join(PROJECT_DIR, legal_name)
    if os.path.isfile(legal_path):
        datas.append((legal_path, "."))
licenses_dir = os.path.join(PROJECT_DIR, "licenses")
if os.path.isdir(licenses_dir):
    datas.append((licenses_dir, "licenses"))

# pystray is LGPL. Ship its unmodified Python source as plain .py files so
# users can inspect and replace it without rebuilding the frozen application.
import pystray as _pystray_package

_pystray_dir = os.path.dirname(_pystray_package.__file__)
for _root, _dirs, _files in os.walk(_pystray_dir):
    for _name in _files:
        if not _name.endswith(".py"):
            continue
        _source = os.path.join(_root, _name)
        _relative = os.path.relpath(_source, _pystray_dir)
        _dest = os.path.join("pystray", os.path.dirname(_relative))
        datas.append((_source, _dest))
binaries = []

# Only the small manifest is bundled; model weights stay outside the build.
manifest = os.path.join(PROJECT_DIR, "models", "manifest.json")
if os.path.isfile(manifest):
    datas.append((manifest, "models"))

assets_dir = os.path.join(PROJECT_DIR, "assets")
if os.path.isdir(assets_dir):
    # Only runtime icon files; source JPG/PNG masters stay in the repository.
    for name in sorted(os.listdir(assets_dir)):
        if name == "app.ico" or name.startswith("app_icon_") or (name.startswith("tray_") and name.endswith(".png")):
            datas.append((os.path.join(assets_dir, name), "assets"))

# Иконка exe необязательна: без сгенерированных ассетов сборка работает как раньше.
app_icon = os.path.join(assets_dir, "app.ico")
if not os.path.isfile(app_icon):
    app_icon = None

# Hooks cover the basics, but collect_all additionally grabs bundled DLLs,
# theme assets and device-driver data that are easy to miss in a one-shot test.
for package in ("onnxruntime", "sounddevice", "PIL", "sv_ttk"):
    pkg_datas, pkg_binaries, pkg_hidden = collect_all(package)
    datas.extend(pkg_datas)
    binaries.extend(pkg_binaries)
    hiddenimports.extend(pkg_hidden)

hiddenimports = list(dict.fromkeys(hiddenimports))

a = Analysis(
    [os.path.join(PROJECT_DIR, "app.py")],
    pathex=[PROJECT_DIR],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[os.path.join(SPECPATH, "pyi_rth_govorun_help.py")],  # noqa: F821
    excludes=["pystray"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="GovoRun",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    icon=app_icon,
    codesign_identity=None,
    entitlements_file=None,
    version=os.path.join(SPECPATH, "version_info.txt"),  # noqa: F821
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="GovoRun",
)
