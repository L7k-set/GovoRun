"""Keep argparse --help usable in the windowed (--noconsole) build.

PyInstaller's Windows windowed bootloader leaves sys.stdout/sys.stderr as None.
argparse writes help to sys.stdout, so without this hook `GovoRun.exe --help`
would die with AttributeError and a non-zero exit code. The hook only activates
for -h/--help and only in the frozen app; normal tray/Tk behaviour is untouched.
"""
import io
import os
import sys


def _redirected_stream(fd):
    """Wrap a standard handle when the parent redirected it; else a sink."""
    try:
        raw = os.fdopen(os.dup(fd), "wb")
    except (OSError, ValueError):
        return io.StringIO()
    return io.TextIOWrapper(raw, encoding="utf-8", errors="replace", line_buffering=True)


if getattr(sys, "frozen", False) and {"-h", "--help"} & set(sys.argv[1:]):
    if sys.stdout is None:
        sys.stdout = _redirected_stream(1)
    if sys.stderr is None:
        sys.stderr = _redirected_stream(2)
