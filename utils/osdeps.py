"""Everything that differs between macOS, Windows and Linux, in one place.

- console: never crash on ✔/→/emoji when the console or a redirect isn't UTF-8 (Windows cp1252),
  and switch on colour codes in the Windows console
- desktop alert: macOS notification centre / Windows alert sound (+ the terminal bell everywhere)
- keep the computer awake while a booking run waits for a drop
- which file means "Chrome already has this profile open"
"""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Iterator

IS_MAC = sys.platform == "darwin"
IS_WINDOWS = os.name == "nt"


def setup_console() -> bool:
    """Make printing safe everywhere. Returns True if ANSI colours will render."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")      # an unprintable ✔ becomes "?" instead of a crash
        except (AttributeError, ValueError):
            pass
    return ansi_ok()


_ansi: bool | None = None


def ansi_ok() -> bool:
    global _ansi
    if _ansi is None:
        _ansi = bool(getattr(sys.stdout, "isatty", lambda: False)()) and (not IS_WINDOWS or _enable_windows_vt())
    return _ansi


def _enable_windows_vt() -> bool:
    try:
        import ctypes
        k = ctypes.windll.kernel32                    # type: ignore[attr-defined]
        h = k.GetStdHandle(-11)                       # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not k.GetConsoleMode(h, ctypes.byref(mode)):
            return False
        return bool(k.SetConsoleMode(h, mode.value | 0x0004))   # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except Exception:
        return False


def desktop_alert(title: str, detail: str) -> None:
    """Best-effort OS alert. The terminal bell and the dashboard banner happen elsewhere."""
    safe = lambda s: s.replace('"', "'").replace("\\", "/")[:180]
    try:
        if IS_MAC:
            subprocess.Popen(["osascript", "-e",
                              f'display notification "{safe(detail)}" with title "{safe(title)}" sound name "Glass"'],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif IS_WINDOWS:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
    except Exception:
        pass


@contextlib.contextmanager
def keep_awake() -> Iterator[None]:
    """Stop the computer from sleeping while the run is active (e.g. waiting for Monday 8 PM).

    macOS: `caffeinate` tied to this process. Windows: SetThreadExecutionState on this thread
    (the one that runs the booking). Linux: nothing (use your desktop's settings).
    """
    proc = None
    win = False
    try:
        if IS_MAC:
            proc = subprocess.Popen(["caffeinate", "-dims", "-w", str(os.getpid())],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif IS_WINDOWS:
            import ctypes
            # ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
            win = bool(ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x1 | 0x2))  # type: ignore[attr-defined]
    except Exception:
        pass
    try:
        yield
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
        if win:
            try:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)   # type: ignore[attr-defined]
            except Exception:
                pass


def profile_lock(profile: Path) -> Path | None:
    """The lock file Chrome holds while a profile is open: SingletonLock (macOS/Linux), lockfile (Windows)."""
    for name in ("SingletonLock", "lockfile"):
        p = profile / name
        if p.exists() or p.is_symlink():
            return p
    return None
