"""Keep a long-running process from being frozen by its own console window (2026-12-03).

The scheduled tasks run in visible console windows. On Windows a click inside such a window
starts a text selection ("QuickEdit"), and while it lasts every write to the console blocks.
The brain logs from every thread, so one click stops all of them at their next log line: the
loop, the heartbeat thread and the watchdog, which logged before it ended the process. On
2026-12-03 the brain stood still from 03:23 to 04:05 UTC with the process alive, and nothing was
left to say why, because the log went only to that console.

`setup` therefore (1) switches QuickEdit off for this console and (2) sends the log to a file in
the state folder, kept at 5 MB with three older files, instead of to the console.
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
_QUICK_EDIT, _EXTENDED_FLAGS, _STD_INPUT = 0x0040, 0x0080, -10


def quick_edit_off() -> bool:
    """Switch the console's click-to-select mode off. False when there is no Windows console."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        handle = k32.GetStdHandle(_STD_INPUT)
        mode = ctypes.c_uint32()
        if not k32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        new = (mode.value & ~_QUICK_EDIT) | _EXTENDED_FLAGS
        return bool(k32.SetConsoleMode(handle, new))
    except Exception:  # noqa: BLE001 - no console, or not allowed: the file log still helps
        return False


def setup(name: str, folder: str | Path, level: int = logging.INFO) -> Path:
    """Log to `<folder>/<name>.log` and make the console harmless. Returns the log's path."""
    quick_edit_off()
    path = Path(folder) / f"{name}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter(FORMAT))
    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(level)
    return path
