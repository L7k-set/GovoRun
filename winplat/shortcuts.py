"""Portable shortcuts: Startup and Desktop .lnk files.

Portable GovoRun does not write HKCU\\...\\Run. Autostart is a shortcut in the
per-user Startup folder; the desktop icon is a separate optional shortcut.
Shortcuts are created through WScript.Shell (PowerShell) and never through an
installer. All targets come from the shared `winplat.launch` spec.
"""
from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

from core.paths import PRODUCT_NAME
from winplat import launch

logger = logging.getLogger(__name__)

SHORTCUT_NAME = f"{PRODUCT_NAME}.lnk"
AUTOSTART_FLAG = launch.AUTOSTART_FLAG
CREATE_NO_WINDOW = 0x08000000


def startup_dir() -> Path:
    override = os.environ.get("GOVORUN_STARTUP_DIR")
    if override:
        return Path(override)
    appdata = os.environ.get("APPDATA") or str(
        Path.home() / "AppData" / "Roaming"
    )
    return (
        Path(appdata)
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Startup"
    )


def desktop_dir() -> Path:
    override = os.environ.get("GOVORUN_DESKTOP_DIR")
    if override:
        return Path(override)
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    local = home / "Desktop"
    if local.is_dir():
        return local
    onedrive = os.environ.get("OneDrive")
    if onedrive and (Path(onedrive) / "Desktop").is_dir():
        return Path(onedrive) / "Desktop"
    return local


def startup_path() -> Path:
    return startup_dir() / SHORTCUT_NAME


def desktop_path() -> Path:
    return desktop_dir() / SHORTCUT_NAME


def _target() -> tuple[Path, str]:
    """Обратная совместимость: цель и аргументы автозапуска."""
    spec = launch.spec_for(autostart=True)
    return spec.target, spec.arguments


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _powershell(script: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                script,
            ],
            check=True,
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("shortcut_powershell_failed error=%s", type(exc).__name__)
        return None


def _run(script: str) -> bool:
    return _powershell(script) is not None


def _capture(script: str) -> str | None:
    result = _powershell(script)
    if result is None:
        return None
    return result.stdout.strip()


def create_shortcut(path: Path, *, autostart: bool = False) -> bool:
    spec = launch.spec_for(autostart=autostart)
    script = (
        "$w = New-Object -ComObject WScript.Shell; "
        f"$s = $w.CreateShortcut({_ps_quote(str(path))}); "
        f"$s.TargetPath = {_ps_quote(str(spec.target))}; "
        f"$s.WorkingDirectory = {_ps_quote(str(spec.working_dir))}; "
        f"$s.Arguments = {_ps_quote(spec.arguments)}; "
        f"$s.IconLocation = {_ps_quote(str(spec.target))}; "
        "$s.Save()"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    ok = _run(script)
    if ok:
        logger.info("shortcut_created path=%s autostart=%s", path.name, autostart)
    return ok


def read_spec(path: Path) -> launch.LaunchSpec | None:
    """Прочитать цель .lnk; None — ярлык недоступен или нечитаемый."""
    script = (
        "$w = New-Object -ComObject WScript.Shell; "
        f"$s = $w.CreateShortcut({_ps_quote(str(path))}); "
        "Write-Output ($s.TargetPath + [char]9 + $s.Arguments "
        "+ [char]9 + $s.WorkingDirectory)"
    )
    output = _capture(script)
    if not output:
        return None
    parts = output.splitlines()[0].split("\t")
    if len(parts) < 2 or not parts[0].strip():
        return None
    target = Path(parts[0])
    working = Path(parts[2]) if len(parts) > 2 and parts[2].strip() else target.parent
    return launch.LaunchSpec(target=target, arguments=parts[1], working_dir=working)


def remove_shortcut(path: Path) -> bool:
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError as exc:
        logger.warning("shortcut_remove_failed error=%s", type(exc).__name__)
        return False


def is_startup_enabled() -> bool:
    return startup_path().is_file()


def _matches_current(path: Path, *, autostart: bool) -> bool:
    current = read_spec(path)
    if current is None:
        return False
    expected = launch.spec_for(autostart=autostart)
    return (
        os.path.normcase(str(current.target)) == os.path.normcase(str(expected.target))
        and current.arguments == expected.arguments
        and os.path.normcase(str(current.working_dir))
        == os.path.normcase(str(expected.working_dir))
    )


def _desktop_related(current: launch.LaunchSpec) -> bool:
    """Похож ли ярлык на GovoRun без требования autostart-флага."""
    command = launch.normalized(current.run_command())
    return "govorun" in command or launch.normalized(launch.APP_SCRIPT) in command


def is_desktop_enabled() -> bool:
    """Ярлык включён только если он ведёт на текущий GovoRun."""
    path = desktop_path()
    return path.is_file() and _matches_current(path, autostart=False)


def set_startup(enabled: bool) -> bool:
    return (
        create_shortcut(startup_path(), autostart=True)
        if enabled
        else remove_shortcut(startup_path())
    )


def set_desktop(enabled: bool) -> bool:
    path = desktop_path()
    if enabled:
        return create_shortcut(path, autostart=False)
    if not path.exists():
        return True
    current = read_spec(path)
    if current is None or not _desktop_related(current):
        logger.warning("shortcut_foreign_skip path=Desktop")
        return False
    return remove_shortcut(path)


def sync_desktop() -> None:
    """Обновить путь существующего GovoRun-ярлыка после переноса папки.

    Чужой или нечитаемый ярлык не перезаписывается и не удаляется.
    """
    path = desktop_path()
    if not path.is_file():
        return
    current = read_spec(path)
    if current is None:
        logger.warning("shortcut_foreign_skip path=Desktop")
        return
    if _matches_current(path, autostart=False):
        return
    if not _desktop_related(current):
        logger.warning("shortcut_foreign_skip path=Desktop")
        return
    create_shortcut(path, autostart=False)


def sync_startup() -> None:
    """Обновить наш Startup-ярлык после перемещения portable-папки.

    Чужой или нечитаемый ярлык с тем же именем не перезаписывается.
    """
    if not is_startup_enabled():
        return
    current = read_spec(startup_path())
    if current is None or not launch.looks_like(current.run_command()):
        logger.warning("shortcut_foreign_skip path=Startup")
        return
    create_shortcut(startup_path(), autostart=True)
